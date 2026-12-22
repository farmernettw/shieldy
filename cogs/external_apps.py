from __future__ import annotations

import asyncio
import time
from collections import Counter, defaultdict, deque

import discord
from discord.ext import commands

from core.notifications import send_alert
from core.policy import is_whitelisted


class ExternalAppsCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.windows: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=30))
        self.action_at: dict[tuple[int, int], float] = {}

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        config = self.bot.settings.get(message.guild.id)
        if not config.get("enabled", False) or not config.get("unauthorized", True):
            return
        metadata = getattr(message, "interaction_metadata", None)
        if metadata is None or not metadata.is_user_integration():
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
        key = (guild.id, invoker_id)
        now = time.monotonic()
        window = self.windows[key]
        while window and now - window[0][0] > 10:
            window.popleft()
        window.append((now, app_id, message.channel.id, message))
        app_count = Counter(item[1] for item in window).get(app_id, 0)
        channel_count = len({item[2] for item in window})
        is_burst = app_count >= 5 or (channel_count >= 3 and app_count >= 3)
        if not is_burst:
            return
        if is_whitelisted(config, invoker_id, app_id):
            if now - self.action_at.get(key, 0) >= 60:
                self.action_at[key] = now
                await send_alert(
                    self.bot, guild,
                    self.bot.texts.get(
                        "defense.external_whitelisted", user=f"{invoker_name} (<@{invoker_id}>, ID `{invoker_id}`)",
                        app_name=app_name, app_id=app_id,
                        count=app_count, channels=channel_count,
                    ),
                )
            return
        should_punish = now - self.action_at.get(key, 0) >= 60
        if should_punish:
            self.action_at[key] = now
        action = config.get("unauthorized_action", "kick_invoker")
        texts = self.bot.texts
        deleted_count = failed_count = 0
        deletion_result = texts.get("defense.unauthorized_no_delete")
        punishment_result = ""
        if action == "alert":
            if not should_punish:
                return
            punishment_result = texts.get("defense.unauthorized_no_action")
        else:
            targets = [message]
            if should_punish:
                targets = list({
                    item[3].id: item[3] for item in window if item[1] == app_id
                }.values())

            async def delete_one(target: discord.Message) -> bool:
                try:
                    await target.delete()
                    return True
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    return False

            delete_results = await asyncio.gather(*(delete_one(target) for target in targets))
            deleted_count = sum(delete_results)
            failed_count = len(delete_results) - deleted_count
            deletion_result = texts.get(
                "defense.unauthorized_delete_summary", deleted=deleted_count, failed=failed_count
            )
            if not should_punish:
                return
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
