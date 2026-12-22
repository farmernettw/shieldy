from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from datetime import timedelta
from difflib import SequenceMatcher
from pathlib import Path

import discord
from discord.ext import commands

from core.notifications import send_alert
from core.policy import is_whitelisted
from core.texts import TextCatalog
from core.ui import make_embed

log = logging.getLogger("anti_raid.spam")
_TEXT = TextCatalog(Path("locales/zh_TW.json"))
LEVELS = {"Low": (7, 0.92), "Medium": (5, 0.82), "High": (4, 0.70)}


class SpamCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.messages: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=12))
        self.action_at: dict[tuple[int, int], float] = {}

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        # Interaction replies belong to the application flow; do not punish
        # the invoking member as if they authored the reply text.
        if getattr(message, "interaction_metadata", None) is not None:
            return
        webhook_id = message.webhook_id
        if message.author.bot and webhook_id is None:
            return
        config = self.bot.settings.get(message.guild.id)
        if not config.get("enabled", False) or not config.get("spam", True):
            return
        count_limit, similarity = LEVELS.get(config.get("strictness", "Medium"), LEVELS["Medium"])
        now = time.monotonic()
        # Keep webhook IDs separate from member IDs in the per-source rate window.
        key = (message.guild.id, webhook_id or message.author.id)
        recent = self.messages[key]
        while recent and now - recent[0][0] > 8:
            recent.popleft()
        content = message.content.strip().casefold()
        similar_count = sum(
            1 for _, previous in recent
            if content and (previous == content or (
                len(content) >= 20 and SequenceMatcher(None, previous, content).ratio() >= similarity
            ))
        )
        recent.append((now, content))
        if len(recent) < count_limit or not (similar_count >= 2 or len(recent) >= count_limit + 2):
            return

        if is_whitelisted(config, message.author.id):
            if now - self.action_at.get(key, 0) >= 60:
                self.action_at[key] = now
                await send_alert(
                    self.bot, message.guild,
                    self.bot.texts.get("defense.spam_whitelisted", user=message.author.mention,
                                       channel=message.channel.mention),
                )
            return

        deleted = False
        try:
            await message.delete()
            deleted = True
            if now - self.action_at.get(key, 0) < 60:
                return
            self.action_at[key] = now
            if webhook_id is not None:
                try:
                    webhook = await self.bot.fetch_webhook(webhook_id)
                    await webhook.delete(reason="Anti-spam: repetitive webhook messages")
                    result = self.bot.texts.get("defense.webhook_spam_removed", webhook_id=webhook_id)
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    result = self.bot.texts.get("defense.webhook_spam_remove_failed", webhook_id=webhook_id)
                await send_alert(self.bot, message.guild, result)
                return
            action = config.get("spam_action", "timeout")
            reason = self.bot.texts.get("defense.reason_timeout")
            member = message.author if isinstance(message.author, discord.Member) else message.guild.get_member(message.author.id)
            action_name = self.bot.texts.get(f"defense.action_names.{action}")
            if action == "warn":
                await message.channel.send(
                    embed=make_embed(
                        self.bot.texts.get("defense.alert_title"),
                        self.bot.texts.get("defense.spam_warn", user=message.author.mention),
                        discord.Color.orange(),
                    ),
                    allowed_mentions=discord.AllowedMentions(users=[member] if member else []),
                )
            elif action == "timeout" and member:
                minutes = max(1, min(1440, int(config.get("spam_timeout_minutes", 10))))
                await member.timeout(discord.utils.utcnow() + timedelta(minutes=minutes), reason=reason)
            elif action == "kick" and member:
                await member.kick(reason=reason)
            elif action == "ban" and member:
                await message.guild.ban(member, reason=reason, delete_message_seconds=0)
            await send_alert(
                self.bot, message.guild,
                self.bot.texts.get(
                    "defense.spam_punished", user=message.author.mention,
                    channel=message.channel.mention, action=action_name,
                ),
            )
        except (discord.Forbidden, discord.HTTPException, AttributeError):
            log.warning("Could not apply configured spam punishment in guild %s", message.guild.id)
            await send_alert(
                self.bot, message.guild,
                self.bot.texts.get(
                    "defense.spam_punishment_failed", user=message.author.mention,
                    delete_result=self.bot.texts.get(
                        "defense.spam_message_deleted" if deleted else "defense.spam_message_delete_failed"
                    ),
                    action=self.bot.texts.get(f"defense.action_names.{config.get('spam_action', 'timeout')}"),
                ),
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SpamCog(bot))
