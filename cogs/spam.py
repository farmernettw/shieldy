from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord.ext import commands

from core.messages import MessageCleaner, signature, similar
from core.notifications import send_alert
from core.policy import is_whitelisted
from core.ui import make_embed

LEVELS = {"Low": (7, 0.92), "Medium": (5, 0.82), "High": (4, 0.70)}


class SpamCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.messages = defaultdict(lambda: deque(maxlen=20))
        self.action_at = {}
        self.next_sweep = 0.0
        self.cleaner = MessageCleaner()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        guild = message.guild
        if guild is None or getattr(message, "interaction_metadata", None) is not None:
            return
        hook = message.webhook_id
        if message.author.bot and not hook:
            return
        config = self.bot.settings.get(guild.id)
        if not config["enabled"] or not config["spam"]:
            return
        now = time.monotonic()
        if now >= self.next_sweep:
            self.next_sweep = now + 30
            for source, items in list(self.messages.items()):
                if not items or now - items[-1][0] > 8:
                    self.messages.pop(source)
            self.action_at = {k: t for k, t in self.action_at.items() if now - t < 60}
        key = (guild.id, hook, hook or message.author.id)
        recent = self.messages[key]
        while recent and now - recent[0][0] > 8:
            recent.popleft()
        if any(item.id == message.id for _, _, item in recent):
            return
        content = signature(message)
        recent.append((now, content, message))
        count, threshold = LEVELS.get(config["strictness"], LEVELS["Medium"])
        if len(recent) < (3 if hook else count):
            return
        matches = [item for _, previous, item in recent if similar(content, previous, threshold)]
        # Variable embeds may have no text. Only webhooks use a separate high-rate signal.
        if hook and (len(recent) >= 15 or sum(item.mention_everyone for _, _, item in recent) >= 3):
            targets = [item for _, _, item in recent]
        elif len(recent) >= count and len(matches) >= max(3, count - 1):
            targets = matches
        else:
            return
        exempt = is_whitelisted(config, message.author.id, hook)
        action = "exempt" if exempt else "webhook" if hook else config["spam_action"]
        cooldown = (*key, action)
        if cooldown in self.action_at and now - self.action_at[cooldown] < 60:
            if not exempt:
                await self.cleaner.delete([message])
            return
        self.action_at[cooldown] = now
        if exempt:
            await send_alert(self.bot, guild, self.bot.texts.get(
                "defense.spam_whitelisted", user=message.author.mention, channel=message.channel.mention))
            return
        result, (removed, failed) = await asyncio.gather(
            self.apply(message, config, action), self.cleaner.delete(targets)
        )
        await send_alert(self.bot, guild, self.bot.texts.get(
            "defense.spam_summary", source=hook or message.author.id, channel=message.channel.mention,
            matches=len(matches), removed=removed, failed=failed, result=result))

    async def apply(self, message, config, action):
        texts = self.bot.texts
        guild = message.guild
        if message.webhook_id:
            try:
                webhook = await self.bot.fetch_webhook(message.webhook_id)
                if (webhook.guild_id != guild.id or webhook.type != discord.WebhookType.incoming
                        or is_whitelisted(config, webhook.id) or not config["spam"] or not config["enabled"]):
                    return texts.get("defense.webhook_skipped")
                await webhook.delete(reason="Anti-spam: webhook burst")
                return texts.get("defense.webhook_spam_removed", webhook_id=webhook.id)
            except discord.HTTPException:
                return texts.get("defense.webhook_spam_remove_failed", webhook_id=message.webhook_id)
        if action not in ("warn", "timeout", "kick", "ban"):
            return texts.get("panel.invalid_action")
        member = message.author if isinstance(message.author, discord.Member) else guild.get_member(message.author.id)
        reason = texts.get("defense.reason_timeout")
        label = texts.get(f"defense.action_names.{action}")
        try:
            if action == "warn":
                await message.channel.send(
                    embed=make_embed(texts.get("defense.alert_title"),
                                     texts.get("defense.spam_warn", user=message.author.mention), discord.Color.orange()),
                    allowed_mentions=discord.AllowedMentions.none())
            elif not member or member.id == guild.owner_id:
                return texts.get("defense.spam_failed", action=label)
            elif action == "timeout":
                minutes = max(1, min(1440, int(config.get("spam_timeout_minutes", 10))))
                await member.timeout(discord.utils.utcnow() + timedelta(minutes=minutes), reason=reason)
            elif action == "kick":
                await member.kick(reason=reason)
            elif action == "ban":
                await guild.ban(member, reason=reason, delete_message_seconds=0)
            return texts.get("defense.spam_applied", action=label)
        except (discord.HTTPException, ValueError, TypeError):
            return texts.get("defense.spam_failed", action=label)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SpamCog(bot))
