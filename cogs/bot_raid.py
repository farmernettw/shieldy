from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, defaultdict, deque

import discord
from discord.ext import commands

from core.incidents import IncidentReporter
from core.messages import MessageCleaner, signature
from core.notifications import send_alert
from core.policy import is_whitelisted, raid_action
from core.recovery import FINISHED, restrict_bot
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
        self.cleaner = MessageCleaner()
        self.invite_slots = asyncio.Semaphore(3)
        self.restrictions = {}
        self.recent_attempts = {}
        self.next_sweep = 0.0
        self.reporter = IncidentReporter(bot)
        self.event_evidence: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=2000))
        self.bot_messages: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=80))
        self.bot_burst_action_at: dict[tuple[int, int], tuple[str, float]] = {}
        self.seen_audit_entries: dict[int, float] = {}
        self.seen_channel_creates: dict[tuple[int, int], float] = {}
        self.channel_audit_locks: dict[int, asyncio.Lock] = {}
        self.contained_sources: dict[tuple[int, int], float] = {}  # successful bans only
        self.inviter_handled: dict[tuple[int, int, int], float] = {}
        self.inviter_cache_loaded: set[int] = set()

    def sweep(self, now):
        if now < self.next_sweep:
            return
        self.next_sweep = now + 30
        for mapping, ttl in ((self.bot_messages, 5), (self.event_evidence, 120),
                             (self.assessor.events, 8), (self.assessor.deletions, 60)):
            for source, events in list(mapping.items()):
                if not events or now - events[-1][0] > ttl:
                    mapping.pop(source)
        for mapping in (self.contained_sources, self.inviter_handled, self.seen_audit_entries,
                        self.seen_channel_creates):
            for key, timestamp in list(mapping.items()):
                if now - timestamp > 120:
                    mapping.pop(key)
        self.recent_attempts = {k: v for k, v in self.recent_attempts.items() if now - v[0] < 5}
        self.bot_burst_action_at = {k: v for k, v in self.bot_burst_action_at.items() if now - v[1] < 120}

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or not isinstance(message.author, discord.Member) or not message.author.bot:
            return
        if getattr(message, "webhook_id", None) or getattr(message, "interaction_metadata", None):
            return
        config = self.bot.settings.get(message.guild.id)
        if config.get("enabled", False) and config.get("authorized", True):
            await self.observe_bot_message_burst(message)

    async def observe_bot_message_burst(self, message: discord.Message) -> None:
        if self.bot.user and message.author.id == self.bot.user.id:
            return
        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        self.sweep(now)
        window = self.bot_messages[key]
        while window and now - window[0][0] > 5:
            window.popleft()
        if any(item[4].id == message.id for item in window):
            return
        window.append((now, message.channel.id, signature(message), message.mention_everyone, message))
        repeated = max(Counter(item[2] for item in window if item[2]).values(), default=0)
        channel_count = len({item[1] for item in window})
        mass_mention = any(item[3] for item in window)
        config = self.bot.settings.get(message.guild.id)
        trusted = any(role.id in config.get("trusted_role_ids", []) for role in message.author.roles)
        action = "alert" if trusted else raid_action(config, message.author.id)
        last_action, last_time = self.bot_burst_action_at.get(key, (None, 0))
        burst = len(window) >= 30 or (
            len(window) >= 15 and (channel_count >= 3 or repeated >= 5 or mass_mention)
        )
        if last_action == action and now - last_time < 120:
            if action != "alert" and (burst or now - last_time < 5):
                await self.cleaner.delete([message])
            return
        if not burst:
            return
        self.bot_burst_action_at[key] = (action, now)
        assessment = self.assessor.observe(message.guild.id, message.author.id, "message_spam", actor_is_bot=True)
        self.reporter.track(message.guild, message.author.id, True, "message_spam", message.channel.id, assessment)
        if self.alert_only(message.guild, config, message.author.id, trusted):
            return
        data = {
            "level": assessment.level, "score": assessment.score,
            "confidence": assessment.confidence,
            "reasons": [*assessment.reasons, f"{len(window)} messages/5s", f"{channel_count} channels", f"repeat={repeated}", f"mass_mention={mass_mention}"],
        }
        restriction, (removed, failed), _ = await asyncio.gather(
            self.restrict(message.guild, message.author.id, action),
            self.cleaner.delete([item[4] for item in window]),
            self.bot.recovery.add_evidence(
                message.guild, message.author.id, True, "message_spam", message.channel.id, data
            ),
        )
        self.reporter.incidents[message.guild.id]["actions"].add(
            f"即時清理 Bot 訊息 {removed} 則，失敗 {failed} 則。"
        )
        await self.respond(message.guild, message.author.id, True, restriction)

    async def restrict(self, guild, actor_id, action):
        key = (guild.id, actor_id)
        now = time.monotonic()
        if action != "kick_bot" and now - self.contained_sources.get(key, -float("inf")) < 120:
            return "banned"
        attempt = (*key, action)
        previous = self.recent_attempts.get(attempt)
        if previous and now - previous[0] < 5:
            return previous[1]
        if attempt in self.restrictions:
            return await asyncio.shield(self.restrictions[attempt])
        job = self.restrictions[attempt] = asyncio.create_task(restrict_bot(guild, actor_id, action))
        try:
            result = await job
            self.recent_attempts[attempt] = (time.monotonic(), result)
            if result == "banned":
                self.contained_sources[key] = time.monotonic()
            return result
        finally:
            self.restrictions.pop(attempt, None)

    def alert_only(self, guild, config, actor_id, trusted=False):
        if not trusted and raid_action(config, actor_id) != "alert":
            return False
        reason = "白名單" if is_whitelisted(config, actor_id) else "信任來源" if trusted else "只告警設定"
        self.reporter.incidents[guild.id]["actions"].add(
            f"來源 `{actor_id}` 適用{reason}，未執行懲處、清理或復原。"
        )
        self.reporter.queue(guild)
        return True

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

    async def review_invite(self, guild, bot_id, inviter_id):
        config = self.bot.settings.get(guild.id)
        if not config["authorized"] or (self.bot.user and bot_id == self.bot.user.id):
            return
        # bot_add events often arrive without a cached Member or complete roles.
        async with self.invite_slots:
            try:
                member = await guild.fetch_member(bot_id)
            except discord.NotFound:
                return
            except discord.HTTPException:
                await send_alert(self.bot, guild, self.bot.texts.get("defense.invite_unknown", bot_id=bot_id))
                return
        if not member.bot or not config["enabled"] or not config["authorized"]:
            return
        permissions = member.guild_permissions
        dangerous = [flag for flag in (
            "manage_guild", "manage_roles", "manage_channels", "manage_webhooks", "ban_members",
            "kick_members", "mention_everyone",
        ) if getattr(permissions, flag)]
        if permissions.administrator:
            dangerous = ["administrator"]
        elif len(dangerous) < 2:
            return
        trusted = any(role.id in config["trusted_role_ids"] for role in member.roles)
        result = "只告警，請確認是否需要這些權限。"
        if trusted or is_whitelisted(config, bot_id) or bot_id in config["trusted_user_ids"]:
            result = "豁免來源，保留紀錄。"
        elif not guild.me or member.top_role >= guild.me.top_role:
            result = "對方身分組同級或更高，請擁有者檢查。"
        elif config["kick_risky_bots"] and raid_action(config, bot_id) != "alert":
            outcome = await restrict_bot(guild, bot_id, "kick_bot")
            result = {"kicked": "已踢出新 Bot。", "absent": "Bot 已離開。"}.get(
                outcome, "踢出失敗，請檢查權限及身分組。"
            )
        await send_alert(self.bot, guild, self.bot.texts.get(
            "defense.invite_risk", bot_id=bot_id, inviter=inviter_id or "未知",
            permissions="、".join(flag.replace("_", " ").title() for flag in dangerous), result=result,
        ))

    async def record_audit(self, entry: discord.AuditLogEntry) -> None:
        age = (discord.utils.utcnow() - entry.created_at).total_seconds()
        if age > 30:
            return
        now = time.monotonic()
        self.sweep(now)
        if entry.id in self.seen_audit_entries:
            return
        self.seen_audit_entries[entry.id] = now
        guild = entry.guild
        config = self.bot.settings.get(guild.id)
        if not config.get("enabled", False):
            return
        if entry.action == discord.AuditLogAction.channel_delete and self.bot.user and entry.user_id == self.bot.user.id:
            deleted_id = getattr(entry.target, "id", None)
            if config["bot_created_channels"].pop(str(deleted_id), None) is not None:
                self.bot.settings.save()
            return
        if entry.action == discord.AuditLogAction.bot_add:
            target_id = getattr(entry.target, "id", None)
            if entry.user_id and target_id:
                self.contained_sources.pop((guild.id, target_id), None)
                for mode in ("kick_bot", "ban_bot", "ban_pair"):
                    self.recent_attempts.pop((guild.id, target_id, mode), None)
                self.bot_burst_action_at.pop((guild.id, target_id), None)
                self.bot_messages.pop((guild.id, target_id), None)
                config.setdefault("bot_inviters", {})[str(target_id)] = entry.user_id
                self.bot.settings.save()
            if target_id:
                await self.review_invite(guild, target_id, entry.user_id)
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
        resource_channel_id = getattr(entry.target, "channel_id", None)
        if event_type == "webhook_create" and resource_channel_id is None:
            resource_channel_id = getattr(getattr(getattr(entry, "after", None), "channel", None), "id", None)
        if resource_channel_id is None:
            extra = getattr(entry, "extra", None)
            resource_channel_id = getattr(getattr(extra, "channel", None), "id", None) or getattr(extra, "channel_id", None)
        if event_type == "channel_create" and target_id is not None:
            self.seen_channel_creates[(guild.id, target_id)] = now
        key = (guild.id, entry.user_id)
        action = raid_action(config, entry.user_id)
        observed = self.event_evidence[key]
        while observed and now - observed[0][0] > 120:
            observed.popleft()
        if action != "alert" and not trusted:
            observed.append((now, event_type, target_id, actor_is_bot, resource_channel_id, entry.id))
        else:
            observed.clear()
        self.reporter.track(guild, entry.user_id, actor_is_bot, event_type, target_id, assessment)
        if channel_map_changed:
            self.bot.settings.save()
        if not assessment.should_defend:
            if assessment.score >= 5:
                self.reporter.queue(guild)
            return

        if self.alert_only(guild, config, entry.user_id, trusted):
            return

        self.reporter.incidents[guild.id]["actions"].add(f"來源 `{entry.user_id}` 已達處置門檻。")
        self.reporter.queue(guild)
        observed_snapshot = tuple(observed)
        # Each audit entry goes into one batch, even when earlier REST calls are pending.
        observed.clear()
        assessment_data = {
            "level": assessment.level,
            "score": assessment.score,
            "confidence": assessment.confidence,
            "reasons": list(assessment.reasons),
        }
        record = self.bot.recovery.add_evidence_batch(
            guild,
            entry.user_id,
            actor_is_bot,
            [
                (seen_type, seen_target, seen_channel, assessment_data, seen_event_id)
                for _, seen_type, seen_target, _, seen_channel, seen_event_id in observed_snapshot
            ],
        )
        restriction = None
        if actor_is_bot:
            # Start verified channel removal even if hierarchy prevents a kick/ban
            # or a different source holds the recovery lock.
            urgent = {
                target for at, kind, target, bot, _, _ in observed_snapshot
                if bot and kind == "channel_create" and target and now - at <= 8
                and created_channels.get(str(target)) == entry.user_id
            }
            restriction, *_ = await asyncio.gather(
                self.restrict(guild, entry.user_id, action), record,
                *(self.bot.recovery.remove_channel(guild, entry.user_id, target, urgent=True) for target in urgent),
            )
        else:
            await record
        await self.respond(guild, entry.user_id, actor_is_bot, restriction)

    async def respond(self, guild, actor_id, actor_is_bot, restriction=None):
        config = self.bot.settings.get(guild.id)
        action = raid_action(config, actor_id)
        journal = await self.bot.recovery.respond(guild, actor_id, actor_is_bot, restriction=restriction)
        self.update_report(guild, actor_id, actor_is_bot, journal)
        if (actor_is_bot and action == "ban_pair" and journal.get("restriction") == "banned"
                and not journal.get("skipped") and raid_action(config, actor_id) == "ban_pair"):
            inviter_id = await self.find_bot_inviter(guild, config, actor_id)
            if raid_action(config, actor_id) != "ban_pair":
                self.reporter.queue(guild)
                return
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
                invitee_key = (guild.id, actor_id, inviter_id)
                handled_at = self.inviter_handled.get(invitee_key, -float("inf"))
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
        if journal.get("skipped") or journal.get("status") == "missing":
            return
        state["defended"] = True
        if actor_is_bot:
            outcome = {
                "banned": "已封鎖", "kicked": "已踢出", "absent": "已離開伺服器",
                "hierarchy": "對方身分組同級或更高，無法限制來源，已改為清理可管理的資源",
                "failed": "處置失敗，請檢查權限與身分組階級",
            }.get(journal.get("restriction"), "未確認處置結果")
            state["actions"].add(f"Bot `{actor_id}`：{outcome}。")
        elif journal.get("steps", {}).get("source_restricted"):
            state["actions"].add(f"已撤銷來源 `{actor_id}` 可管理的危險身分組。")
        state["cleaned"] = {
            key: max(state["cleaned"].get(key, 0), journal.get("cleaned", {}).get(key, 0))
            for key in ("channels", "roles", "webhooks", "messages")
        }
        if journal.get("restore"):
            state["restore"] = journal["restore"]
        if journal.get("log_restore") and journal["steps"].get("log_channel_restored"):
            state["actions"].add("已恢復日誌頻道。")
        if journal.get("restore") and journal["steps"].get("snapshot_restored"):
            state["actions"].add("已套用伺服器結構備份。")
        if journal.get("failures"):
            state["actions"].add(f"有 {len(journal['failures'])} 項處理錯誤已記入復原日誌。")

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        config = self.bot.settings.get(guild.id)
        if not config.get("enabled", False):
            return
        if config.get("authorized") and guild.id not in self.inviter_cache_loaded:
            self.inviter_cache_loaded.add(guild.id)
            await self.prime_bot_inviters(guild, config)
            await self.prime_bot_channel_creators(guild, config)
        for journal in self.bot.recovery.journals(guild.id):
            if journal.get("status") in FINISHED:
                continue
            actor_id = int(journal["actor_id"])
            await self.bot.recovery.respond(guild, actor_id, bool(journal.get("actor_is_bot")))
            if is_whitelisted(config, actor_id):
                await send_alert(
                    self.bot, guild, self.bot.texts.get("defense.whitelisted_resume", actor_id=actor_id),
                )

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
