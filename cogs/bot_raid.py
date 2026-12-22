from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque

import discord
from discord.ext import commands

from core.incidents import IncidentReporter
from core.notifications import send_alert
from core.policy import is_whitelisted
from core.risk import ThreatAssessor

log = logging.getLogger("anti_raid.bot_raid")
EVENT_NAMES = {
    discord.AuditLogAction.channel_delete: "channel_delete",
    discord.AuditLogAction.channel_create: "channel_create",
    discord.AuditLogAction.channel_update: "channel_update",
    discord.AuditLogAction.role_delete: "role_delete",
    discord.AuditLogAction.role_create: "role_create",
    discord.AuditLogAction.role_update: "role_update",
    discord.AuditLogAction.webhook_create: "webhook_create",
    discord.AuditLogAction.guild_update: "guild_update",
}


class BotRaidCog(commands.Cog):
    """Audit Log detection, bot-message burst detection, and fast containment."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.assessor = ThreatAssessor()
        self.reporter = IncidentReporter(bot)
        self.event_evidence: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=2000))
        self.bot_messages: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=80))
        self.bot_burst_action_at: dict[tuple[int, int], float] = {}
        self.seen_audit_entries: dict[int, float] = {}
        self.seen_channel_creates: dict[tuple[int, int], float] = {}
        self.channel_audit_locks: dict[int, asyncio.Lock] = {}
        self.contained_sources: dict[tuple[int, int], float] = {}
        self.inviter_handled: dict[tuple[int, int, int], float] = {}
        self.inviter_cache_loaded: set[int] = set()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or not isinstance(message.author, discord.Member) or not message.author.bot:
            return
        config = self.bot.settings.get(message.guild.id)
        if config.get("enabled", False) and config.get("authorized", True):
            await self.observe_bot_message_burst(message)

    async def observe_bot_message_burst(self, message: discord.Message) -> None:
        if self.bot.user and message.author.id == self.bot.user.id:
            return
        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        window = self.bot_messages[key]
        while window and now - window[0][0] > 5:
            window.popleft()
        signature = message.content.strip().casefold()[:250]
        window.append((now, message.channel.id, signature, "@everyone" in message.content or "@here" in message.content))
        repeated = max(
            (sum(1 for item in window if item[2] == value) for value in {item[2] for item in window} if value),
            default=0,
        )
        channel_count = len({item[1] for item in window})
        mass_mention = any(item[3] for item in window)
        if not (
            len(window) >= 30
            or (len(window) >= 15 and (channel_count >= 3 or repeated >= 5 or mass_mention))
        ) or now - self.bot_burst_action_at.get(key, 0) < 120:
            return
        self.bot_burst_action_at[key] = now
        assessment = self.assessor.observe(message.guild.id, message.author.id, "message_spam", actor_is_bot=True)
        if is_whitelisted(self.bot.settings.get(message.guild.id), message.author.id):
            self.reporter.track(message.guild, message.author.id, True, "message_spam", message.channel.id, assessment)
            state = self.reporter.incidents[message.guild.id]
            state["actions"].add(f"白名單來源 Bot `{message.author.id}` 觸發訊息洪水；已保留紀錄，未執行懲處或清理。")
            self.reporter.queue(message.guild)
            return
        data = {
            "level": assessment.level, "score": assessment.score,
            "confidence": assessment.confidence,
            "reasons": [*assessment.reasons, f"{len(window)} messages/5s", f"{channel_count} channels", f"repeat={repeated}", f"mass_mention={mass_mention}"],
        }
        await self.bot.recovery.add_evidence(
            message.guild, message.author.id, True, "message_spam", message.channel.id, data
        )
        journal = await self.bot.recovery.respond(message.guild, message.author.id, True)
        state_assessment = assessment
        self.reporter.track(message.guild, message.author.id, True, "message_spam", message.channel.id, state_assessment)
        state = self.reporter.incidents[message.guild.id]
        state["defended"] = True
        state["actions"].add(f"已封鎖大量發送訊息的 Bot `{message.author.id}`。")
        state["cleaned"] = {
            key: max(state["cleaned"].get(key, 0), journal.get("cleaned", {}).get(key, 0))
            for key in ("channels", "roles", "webhooks", "messages")
        }
        state["restore"] = journal.get("restore", state["restore"])
        self.reporter.queue(message.guild)

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        try:
            await self.record_audit(entry)
        except Exception:
            log.exception("Audit event handling failed")

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        guild = channel.guild
        config = self.bot.settings.get(guild.id)
        if not config.get("enabled", False) or not config.get("authorized", True):
            return
        key = (guild.id, channel.id)
        if key in self.seen_channel_creates:
            return
        lock = self.channel_audit_locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            if key in self.seen_channel_creates:
                return
            for delay in (0.0, 0.2, 0.5):
                if delay:
                    await asyncio.sleep(delay)
                try:
                    entries = [
                        entry async for entry in guild.audit_logs(
                            limit=20, action=discord.AuditLogAction.channel_create
                        )
                    ]
                    for entry in reversed(entries):
                        await self.record_audit(entry)
                    if key in self.seen_channel_creates:
                        return
                except (discord.Forbidden, discord.HTTPException):
                    log.warning("Could not attribute new channel %s in guild %s", channel.id, guild.id)
                    return

    async def record_audit(self, entry: discord.AuditLogEntry) -> None:
        age = (discord.utils.utcnow() - entry.created_at).total_seconds()
        if age > 30:
            return
        now = time.monotonic()
        for entry_id, seen_at in list(self.seen_audit_entries.items()):
            if now - seen_at > 120:
                self.seen_audit_entries.pop(entry_id, None)
        for channel_key, seen_at in list(self.seen_channel_creates.items()):
            if now - seen_at > 120:
                self.seen_channel_creates.pop(channel_key, None)
        if entry.id in self.seen_audit_entries:
            return
        self.seen_audit_entries[entry.id] = now
        guild = entry.guild
        config = self.bot.settings.get(guild.id)
        if not config.get("enabled", False):
            return
        if entry.action == discord.AuditLogAction.bot_add:
            target_id = getattr(entry.target, "id", None)
            if entry.user_id and target_id:
                config.setdefault("bot_inviters", {})[str(target_id)] = entry.user_id
                self.bot.settings.save()
            return
        if not config.get("authorized", True) or entry.user_id is None:
            return
        if self.bot.user and entry.user_id == self.bot.user.id:
            return
        event_type = EVENT_NAMES.get(entry.action)
        if event_type is None:
            return

        actor = entry.user
        member = actor if isinstance(actor, discord.Member) else guild.get_member(entry.user_id)
        actor_is_bot = bool(
            getattr(actor, "bot", False) or (member and member.bot)
            or str(entry.user_id) in config.get("bot_inviters", {})
        )
        trusted = entry.user_id in set(config.get("trusted_user_ids", []))
        trusted_roles = set(config.get("trusted_role_ids", []))
        trusted = trusted or bool(
            isinstance(member, discord.Member) and any(role.id in trusted_roles for role in member.roles)
        )
        target_id = getattr(entry.target, "id", None)
        created_channels = config.setdefault("bot_created_channels", {})
        if not actor_is_bot:
            actor_is_bot = any(int(bot_id) == entry.user_id for bot_id in created_channels.values())
        non_self_channel_delete = False
        channel_map_changed = False
        if event_type == "channel_create" and target_id is not None:
            if actor_is_bot:
                created_channels[str(target_id)] = entry.user_id
            else:
                created_channels.pop(str(target_id), None)
            channel_map_changed = True
        elif event_type == "channel_delete" and target_id is not None:
            non_self_channel_delete = actor_is_bot and created_channels.get(str(target_id)) != entry.user_id
            created_channels.pop(str(target_id), None)
            channel_map_changed = True
        assessment = self.assessor.observe(
            guild.id, entry.user_id, event_type, actor_is_bot=actor_is_bot,
            is_owner=entry.user_id == guild.owner_id, trusted=trusted,
            non_self_channel_delete=non_self_channel_delete,
        )
        # A confirmed foreign-channel deletion is the fastest containment path:
        # ban before disk writes, incident formatting, or recovery journal work.
        if non_self_channel_delete and not is_whitelisted(config, entry.user_id):
            try:
                await guild.ban(
                    discord.Object(id=entry.user_id),
                    reason="Anti-raid: bot deleted a channel it did not create",
                    delete_message_seconds=0,
                )
                self.contained_sources[(guild.id, entry.user_id)] = time.monotonic()
            except discord.NotFound:
                self.contained_sources[(guild.id, entry.user_id)] = time.monotonic()
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Immediate foreign-channel deletion ban failed in guild %s", guild.id)
        if channel_map_changed:
            self.bot.settings.save()
        resource_channel_id = getattr(entry.target, "channel_id", None)
        if resource_channel_id is None:
            extra = getattr(entry, "extra", None)
            resource_channel_id = getattr(getattr(extra, "channel", None), "id", None) or getattr(extra, "channel_id", None)
        if event_type == "channel_create" and target_id is not None:
            self.seen_channel_creates[(guild.id, target_id)] = now
        key = (guild.id, entry.user_id)
        observed = self.event_evidence[key]
        while observed and now - observed[0][0] > 120:
            observed.popleft()
        observed.append((now, event_type, target_id, actor_is_bot, resource_channel_id, entry.id))
        self.reporter.track(guild, entry.user_id, actor_is_bot, event_type, target_id, assessment)
        if not assessment.should_defend:
            if assessment.score >= 5:
                self.reporter.queue(guild)
            return

        if is_whitelisted(config, entry.user_id):
            self.reporter.incidents[guild.id]["actions"].add(
                f"白名單來源 `{entry.user_id}` 觸發防禦門檻；已保留事件紀錄，未執行懲處或復原。"
            )
            self.reporter.queue(guild)
            return

        source_key = (guild.id, entry.user_id)
        already_restricted = now - self.contained_sources.get(source_key, 0) < 120
        if actor_is_bot and not already_restricted:
            try:
                await guild.ban(
                    discord.Object(id=entry.user_id),
                    reason="Anti-raid: confirmed destructive bot activity",
                    delete_message_seconds=0,
                )
                already_restricted = True
            except discord.NotFound:
                already_restricted = True
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Immediate attacker Bot ban failed in guild %s", guild.id)
            if already_restricted:
                self.contained_sources[source_key] = time.monotonic()

        observed_snapshot = tuple(observed)
        assessment_data = {
            "level": assessment.level,
            "score": assessment.score,
            "confidence": assessment.confidence,
            "reasons": list(assessment.reasons),
        }
        await self.bot.recovery.add_evidence_batch(
            guild,
            entry.user_id,
            actor_is_bot,
            [
                (seen_type, seen_target, seen_channel, assessment_data, seen_event_id)
                for _, seen_type, seen_target, _, seen_channel, seen_event_id in observed_snapshot
            ],
        )
        journal = await self.bot.recovery.respond(
            guild, entry.user_id, actor_is_bot,
            source_already_restricted=already_restricted,
        )
        self.update_report(guild, entry.user_id, actor_is_bot, journal)
        if actor_is_bot and config.get("authorized_action", "ban_pair") == "ban_pair":
            inviter_id = await self.find_bot_inviter(guild, config, entry.user_id)
            state = self.reporter.incidents[guild.id]
            if inviter_id is None:
                state["actions"].add("未能從 Audit Log 確認攻擊 Bot 的邀請者。")
            elif inviter_id == guild.owner_id:
                state["inviters"].add(inviter_id)
                state["users"].add(inviter_id)
                state["actions"].add(f"邀請者 `{inviter_id}` 是伺服器 Owner，Discord 不允許 Bot 封鎖。")
            elif is_whitelisted(config, inviter_id):
                state["inviters"].add(inviter_id)
                state["users"].add(inviter_id)
                state["actions"].add(f"邀請者 `{inviter_id}` 在白名單中，保留紀錄但不執行邀請者懲處。")
            else:
                state["inviters"].add(inviter_id)
                state["users"].add(inviter_id)
                invitee_key = (guild.id, entry.user_id, inviter_id)
                handled_at = self.inviter_handled.get(invitee_key, 0.0)
                banned = time.monotonic() - handled_at < 120
                if not banned:
                    try:
                        await guild.ban(discord.Object(id=inviter_id), reason="Anti-raid: inviter of confirmed malicious bot", delete_message_seconds=0)
                        banned = True
                    except (discord.Forbidden, discord.HTTPException):
                        banned = False
                    if banned:
                        self.inviter_handled[invitee_key] = time.monotonic()
                state["actions"].add(
                    f"已封鎖邀請者 `{inviter_id}`。" if banned else f"邀請者 `{inviter_id}` 封鎖失敗。"
                )
        self.reporter.queue(guild)

    def update_report(self, guild: discord.Guild, actor_id: int, actor_is_bot: bool, journal: dict) -> None:
        state = self.reporter.incidents[guild.id]
        state["defended"] = True
        if actor_is_bot and journal.get("steps", {}).get("source_restricted"):
            state["actions"].add(f"已封鎖攻擊 Bot `{actor_id}`。")
        elif journal.get("steps", {}).get("source_restricted"):
            state["actions"].add(f"已撤銷來源 `{actor_id}` 可管理的危險身分組。")
        state["cleaned"] = {
            key: max(state["cleaned"].get(key, 0), journal.get("cleaned", {}).get(key, 0))
            for key in ("channels", "roles", "webhooks", "messages")
        }
        if journal.get("restore"):
            state["restore"] = journal["restore"]
        if journal.get("steps", {}).get("log_channel_restored"):
            state["actions"].add("已恢復日誌頻道。")
        if journal.get("steps", {}).get("snapshot_restored"):
            state["actions"].add("已套用伺服器結構備份。")
        if journal.get("failures"):
            state["actions"].add(f"有 {len(journal['failures'])} 項處理錯誤已記入復原日誌。")

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        config = self.bot.settings.get(guild.id)
        if not config.get("enabled", False):
            return
        if guild.id not in self.inviter_cache_loaded:
            self.inviter_cache_loaded.add(guild.id)
            await self.prime_bot_inviters(guild, config)
            await self.prime_bot_channel_creators(guild, config)
        journal = self.bot.recovery.read(guild.id)
        if journal and journal.get("status") != "complete":
            if is_whitelisted(config, int(journal["actor_id"])):
                await send_alert(
                    self.bot, guild,
                    self.bot.texts.get("defense.whitelisted_resume", actor_id=journal["actor_id"]),
                )
                return
            await self.bot.recovery.respond(guild, int(journal["actor_id"]), bool(journal.get("actor_is_bot")))

    async def prime_bot_inviters(self, guild: discord.Guild, config: dict | None = None) -> None:
        config = config or self.bot.settings.get(guild.id)
        try:
            latest: dict[int, tuple[object, int]] = {}
            async for entry in guild.audit_logs(limit=100, action=discord.AuditLogAction.bot_add):
                target_id = getattr(entry.target, "id", None)
                if target_id and entry.user_id:
                    previous = latest.get(target_id)
                    if previous is None or entry.created_at > previous[0]:
                        latest[target_id] = (entry.created_at, entry.user_id)
            inviters = config.setdefault("bot_inviters", {})
            changed = False
            for target_id, (_, inviter_id) in latest.items():
                if inviters.get(str(target_id)) != inviter_id:
                    inviters[str(target_id)] = inviter_id
                    changed = True
            if changed:
                self.bot.settings.save()
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not prime Bot inviter map for guild %s", guild.id)

    async def prime_bot_channel_creators(self, guild: discord.Guild, config: dict | None = None) -> None:
        """Backfill known Bot-created channels so deletion checks survive restarts."""
        config = config or self.bot.settings.get(guild.id)
        current_channel_ids = {channel.id for channel in guild.channels}
        created_channels = config.setdefault("bot_created_channels", {})
        changed = False
        try:
            async for entry in guild.audit_logs(limit=100, action=discord.AuditLogAction.channel_create):
                channel_id = getattr(entry.target, "id", None)
                if channel_id not in current_channel_ids or not entry.user_id:
                    continue
                actor = entry.user
                member = actor if isinstance(actor, discord.Member) else guild.get_member(entry.user_id)
                actor_is_bot = bool(
                    getattr(actor, "bot", False) or (member and member.bot)
                    or str(entry.user_id) in config.get("bot_inviters", {})
                )
                if actor_is_bot and created_channels.get(str(channel_id)) != entry.user_id:
                    created_channels[str(channel_id)] = entry.user_id
                    changed = True
            if changed:
                self.bot.settings.save()
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not prime Bot channel creators for guild %s", guild.id)

    async def find_bot_inviter(self, guild: discord.Guild, config: dict, bot_id: int) -> int | None:
        try:
            latest = None
            async for entry in guild.audit_logs(limit=100, action=discord.AuditLogAction.bot_add):
                if getattr(entry.target, "id", None) != bot_id or not entry.user_id:
                    continue
                if latest is None or entry.created_at > latest.created_at:
                    latest = entry
            if latest is not None:
                inviter_id = latest.user_id
                if config.setdefault("bot_inviters", {}).get(str(bot_id)) != inviter_id:
                    config["bot_inviters"][str(bot_id)] = inviter_id
                    self.bot.settings.save()
                return inviter_id
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not resolve bot inviter in guild %s", guild.id)
        return None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(BotRaidCog(bot))
