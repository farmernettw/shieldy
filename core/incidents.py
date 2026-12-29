from __future__ import annotations

import asyncio
import time
from collections import Counter

import discord

from core.ui import make_embed


class IncidentReporter:
    """Aggregate one server incident and update a single owner-facing report."""

    def __init__(self, bot) -> None:
        self.bot = bot
        self.incidents: dict[int, dict] = {}
        self.report_tasks: dict[int, asyncio.Task] = {}
        self.dirty: set[int] = set()
        self.dm_messages: dict[int, discord.Message] = {}
        self.log_messages: dict[int, discord.Message] = {}

    def track(self, guild: discord.Guild, actor_id: int, actor_is_bot: bool,
              event_type: str, target_id: int | None, assessment) -> None:
        now = time.monotonic()
        state = self.incidents.get(guild.id)
        if state is None or now - state["last_seen"] > 30:
            state = {
                "started": now, "last_seen": now, "events": Counter(), "actors": {},
                "channels": set(), "roles": set(), "webhooks": set(), "users": set(),
                "inviters": set(), "score": 0, "confidence": 0.0, "level": "low",
                "defended": False, "actions": set(),
                "cleaned": {"channels": 0, "roles": 0, "webhooks": 0, "messages": 0},
                "restore": {"created": 0, "updated": 0, "failed": 0},
            }
            self.incidents[guild.id] = state
            self.dm_messages.pop(guild.id, None)
            self.log_messages.pop(guild.id, None)
        state["last_seen"] = now
        state["events"][event_type] += 1
        state["actors"][actor_id] = actor_is_bot
        state["users"].add(actor_id)
        state["score"] = max(state["score"], assessment.score)
        state["confidence"] = max(state["confidence"], assessment.confidence)
        rank = {"low": 0, "elevated": 1, "high": 2, "critical": 3}
        if rank.get(assessment.level, 0) > rank.get(state["level"], 0):
            state["level"] = assessment.level
        if target_id is not None:
            if event_type.startswith("channel_"):
                state["channels"].add(target_id)
            elif event_type.startswith("role_"):
                state["roles"].add(target_id)
            elif event_type == "webhook_create":
                state["webhooks"].add(target_id)

    def queue(self, guild: discord.Guild) -> None:
        self.dirty.add(guild.id)
        old_task = self.report_tasks.get(guild.id)
        if old_task and not old_task.done():
            return

        async def flush() -> None:
            while guild.id in self.dirty:
                await asyncio.sleep(3)
                self.dirty.discard(guild.id)
                await publish()

        async def publish() -> None:
            state = self.incidents.get(guild.id)
            if state is None:
                return
            embed = self.make_embed(state)
            log_message = self.log_messages.get(guild.id)
            if log_message is not None:
                try:
                    await log_message.edit(embed=embed)
                except discord.HTTPException:
                    self.log_messages.pop(guild.id, None)
            if guild.id not in self.log_messages:
                await self.deliver(guild, embed)
            dm_message = self.dm_messages.get(guild.id)
            if dm_message is not None:
                try:
                    await dm_message.edit(embed=embed)
                except discord.HTTPException:
                    self.dm_messages.pop(guild.id, None)

        self.report_tasks[guild.id] = asyncio.create_task(flush())

    def make_embed(self, state: dict) -> discord.Embed:
        embed = make_embed(
            "防禦事件處理總表",
            color=discord.Color.red() if state["defended"] else discord.Color.orange(),
        )
        event_summary = "；".join(
            f"{kind}×{count}" for kind, count in sorted(state["events"].items())
        )
        embed.add_field(
            name="威脅判斷",
            value=f"等級：**{state['level']}**　分數：**{state['score']}**　信心：**{state['confidence']:.2f}**\n{event_summary}"[:1024],
            inline=False,
        )
        actors = [
            f"<@{user_id}>（{'Bot' if is_bot else '使用者'}，ID `{user_id}`）"
            for user_id, is_bot in state["actors"].items()
        ]
        inviters = [f"<@{user_id}>（ID `{user_id}`）" for user_id in state["inviters"]]
        embed.add_field(
            name="來源與邀請者",
            value=("來源：" + ("\n".join(actors) if actors else "未取得")
            + "\n邀請者：" + ("\n".join(inviters) if inviters else "未取得／不適用"))[:1024],
            inline=False,
        )

        def format_ids(values: set[int], mention: str) -> str:
            ordered = sorted(values)
            rows = [f"{mention.format(id=value)} (`{value}`)" for value in ordered[:6]]
            if len(ordered) > 6:
                rows.append(f"另有 {len(ordered) - 6} 項")
            return "、".join(rows) if rows else "無可確認項目"

        table = "\n".join((
            "```text", "資源       受影響目標／數量",
            f"頻道       {format_ids(state['channels'], '<#{id}>')}",
            f"身分組     {format_ids(state['roles'], '<@&{id}>')}",
            f"用戶       {format_ids(state['users'], '<@{id}>')}",
            f"Webhook    {len(state['webhooks'])} 個（ID：{', '.join(map(str, sorted(state['webhooks'])[:6])) or '無'}）",
            "```",
        ))
        embed.add_field(name="影響範圍", value=table[:1024], inline=False)
        actions = sorted(state["actions"]) or ["僅監控告警，未達自動防禦門檻。"]
        embed.add_field(name="已執行處置", value="\n".join(f"• {item}" for item in actions)[:1024], inline=False)
        cleaned, restore = state["cleaned"], state["restore"]
        embed.add_field(
            name="清理與復原結果",
            value=(f"清除：頻道 {cleaned['channels']}、身分組 {cleaned['roles']}、Webhook {cleaned['webhooks']}、訊息 {cleaned['messages']}\n"
                   f"備份復原：新建 {restore['created']}、更新 {restore['updated']}、失敗 {restore['failed']}"),
            inline=False,
        )
        embed.set_footer(text=f"事件持續約 {max(1, int(state['last_seen'] - state['started']))} 秒；依 Audit Log 可確認項目彙整")
        return embed

    async def deliver(self, guild: discord.Guild, embed: discord.Embed) -> None:
        config = self.bot.settings.get(guild.id)
        candidates = (
            guild.get_channel(config.get("log_channel_id")) if config.get("log_channel_id") else None,
            guild.get_channel(config.get("setup_channel_id")) if config.get("setup_channel_id") else None,
        )
        for channel in dict.fromkeys(item for item in candidates if item is not None):
            try:
                self.log_messages[guild.id] = await channel.send(embed=embed)
                return
            except discord.HTTPException:
                continue
        try:
            owner = guild.owner or await guild.fetch_member(guild.owner_id)
            self.dm_messages[guild.id] = await owner.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass
