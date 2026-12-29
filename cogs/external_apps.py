from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque

import discord
from discord.ext import commands

from core.messages import MessageCleaner
from core.notifications import send_alert
from core.policy import is_whitelisted


class ExternalAppsCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.cleaner = MessageCleaner()
        self.windows: dict[tuple[int, int, int], deque] = defaultdict(lambda: deque(maxlen=30))
        self.action_at: dict[tuple, float] = {}
        self.next_sweep = 0.0

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        config = self.bot.settings.get(message.guild.id)
        if not config.get("enabled", False) or not config.get("unauthorized", True):
            return
        metadata = getattr(message, "interaction_metadata", None)
        if not getattr(metadata, "user", None) or not metadata.is_user_integration():
            return
        await self.handle_message(message, config, metadata)

    async def handle_message(self, message: discord.Message, config: dict, metadata=None) -> None:
        guild = message.guild
        metadata = metadata or message.interaction_metadata
        app_id = message.application_id or message.author.id
        invoker_id = metadata.user.id
        app = message.application
        app_name = getattr(app, "name", None) or getattr(message.author, "name", None) or "Discord 未提供名稱"
        invoker_name = getattr(metadata.user, "global_name", None) or getattr(metadata.user, "name", None) or "Discord 使用者"
        key = (guild.id, invoker_id, app_id)
        now = time.monotonic()
        if now >= self.next_sweep:
            self.next_sweep = now + 30
            for source, items in list(self.windows.items()):
                if not items or now - items[-1][0] > 10:
                    self.windows.pop(source)
            self.action_at = {k: t for k, t in self.action_at.items() if now - t < 60}
        window = self.windows[key]
        while window and now - window[0][0] > 10:
            window.popleft()
        if any(item.id == message.id for _, item in window):
            return
        window.append((now, message))
        app_count = len(window)
        channel_count = len({item.channel.id for _, item in window})
        if app_count < 5 and not (channel_count >= 3 and app_count >= 3):
            return
        action = config.get("unauthorized_action", "kick_invoker")
        if action not in ("kick_invoker", "ban_invoker", "ban_app"):
            action = "alert"
        cooldown = (*key, action)
        if is_whitelisted(config, invoker_id, app_id):
            cooldown = (*key, "exempt")
            if cooldown not in self.action_at or now - self.action_at[cooldown] >= 60:
                self.action_at[cooldown] = now
                await send_alert(
                    self.bot, guild,
                    self.bot.texts.get(
                        "defense.external_whitelisted", user=f"{invoker_name} (<@{invoker_id}>, ID `{invoker_id}`)",
                        app_name=app_name, app_id=app_id,
                        count=app_count, channels=channel_count,
                    ),
                )
            return
        first = cooldown not in self.action_at or now - self.action_at[cooldown] >= 60
        if first:
            self.action_at[cooldown] = now
        texts = self.bot.texts

        async def punish():
            if action == "kick_invoker":
                try:
                    await guild.kick(discord.Object(id=invoker_id), reason=texts.get("defense.reason_unauthorized"))
                    punishment_result = texts.get(
                        "defense.unauthorized_kick_success", user=invoker_name, user_id=invoker_id
                    )
                except discord.NotFound:
                    punishment_result = texts.get(
                        "defense.unauthorized_kick_not_member", user=invoker_name, user_id=invoker_id
                    )
                except (discord.Forbidden, discord.HTTPException):
                    punishment_result = texts.get(
                        "defense.unauthorized_kick_failed_for_user", user=invoker_name, user_id=invoker_id
                    )
            elif action == "ban_invoker":
                try:
                    await guild.ban(discord.Object(id=invoker_id), reason=texts.get("defense.reason_unauthorized"), delete_message_seconds=0)
                    punishment_result = texts.get(
                        "defense.unauthorized_ban_user_success", user=invoker_name, user_id=invoker_id
                    )
                except (discord.Forbidden, discord.HTTPException):
                    punishment_result = texts.get(
                        "defense.unauthorized_ban_user_failed", user=invoker_name, user_id=invoker_id
                    )
            elif action == "ban_app":
                try:
                    await guild.ban(discord.Object(id=app_id), reason=texts.get("defense.reason_unauthorized"), delete_message_seconds=0)
                    punishment_result = texts.get(
                        "defense.unauthorized_ban_app_success", app_name=app_name, app_id=app_id
                    )
                except (discord.Forbidden, discord.HTTPException):
                    punishment_result = texts.get(
                        "defense.unauthorized_ban_app_failed", app_name=app_name, app_id=app_id
                    )
            return punishment_result

        if action == "alert":
            if not first:
                return
            deletion_result = texts.get("defense.unauthorized_no_delete")
            punishment_result = texts.get("defense.unauthorized_no_action")
        elif not first:
            await self.cleaner.delete([message])
            return
        else:
            targets = [item for _, item in window]
            punishment_result, (deleted, failed) = await asyncio.gather(punish(), self.cleaner.delete(targets))
            deletion_result = texts.get("defense.unauthorized_delete_summary", deleted=deleted, failed=failed)
        await send_alert(
            self.bot, guild,
            texts.get(
                "defense.unauthorized_incident_report",
                user=invoker_name, user_id=invoker_id, app_name=app_name, app_id=app_id,
                count=app_count, channels=channel_count, channel=message.channel.mention,
                deletion=deletion_result, action=punishment_result,
            ),
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ExternalAppsCog(bot))
