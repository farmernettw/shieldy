from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord

from core.policy import is_whitelisted, raid_action

log = logging.getLogger("anti_raid.recovery")

MAX_ATTEMPTS = 3
STALE_AFTER = timedelta(hours=24)  # older journals are never replayed
REOPEN_WINDOW = timedelta(seconds=120)
FINISHED = ("complete", "failed")
# Only these event types justify applying a snapshot.
NEEDS_RESTORE = {"channel_delete", "channel_update", "role_delete", "role_update", "guild_update"}
CREATE_EVENTS = ("channel_create", "role_create", "webhook_create")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _age(value: str | None) -> timedelta:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return timedelta.max
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - parsed


async def restrict_bot(guild: discord.Guild, actor_id: int, action: str) -> str:
    member = guild.get_member(actor_id) if hasattr(guild, "get_member") else None
    if member and guild.me and member.top_role >= guild.me.top_role:
        return "hierarchy"
    target = discord.Object(id=actor_id)
    reason = "Anti-raid: confirmed destructive bot activity"
    try:
        if action == "kick_bot":
            await guild.kick(target, reason=reason)
            return "kicked"
        if action in ("ban_bot", "ban_pair"):
            await guild.ban(target, reason=reason, delete_message_seconds=0)
            return "banned"
        return "skipped"
    except discord.NotFound:
        return "absent" if action == "kick_bot" else "failed"
    except discord.HTTPException:
        log.exception("Bot restriction failed in guild %s", guild.id)
        return "failed"


class RecoveryCoordinator:
    """Persistent, restartable response journal for one guild at a time."""

    def __init__(self, root: Path, backups, settings) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.backups = backups
        self.settings = settings
        self.locks: dict[int, asyncio.Lock] = {}
        self.channel_slots = asyncio.Semaphore(5)
        self.channel_jobs = {}
        self.channel_results = {}

    def path_for(self, guild_id: int, actor_id: int) -> Path:
        return self.root / f"{guild_id}_{actor_id}.json"

    def _write(self, data: dict) -> None:
        path = self.path_for(data["guild_id"], data["actor_id"])
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)

    def _load(self, path: Path) -> dict | None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            log.exception("Could not read recovery journal %s", path.name)
            return None

    def _migrate(self, guild_id: int) -> None:
        """Rename the old one-file-per-guild journal to the per-actor name."""
        legacy = self.root / f"{guild_id}.json"
        data = self._load(legacy) if legacy.exists() else None
        if data and "actor_id" in data:
            target = self.path_for(guild_id, data["actor_id"])
            if not target.exists():
                legacy.replace(target)

    def read(self, guild_id: int, actor_id: int | None = None) -> dict | None:
        """With actor_id: that journal. Without: the oldest unfinished one,
        else a recently failed one (so periodic snapshots stay paused)."""
        if actor_id is not None:
            self._migrate(guild_id)
            return self._load(self.path_for(guild_id, actor_id))
        journals = self.journals(guild_id)
        for data in journals:
            if data.get("status") not in FINISHED:
                return data
        for data in journals:
            if data.get("status") == "failed" and _age(data.get("finished_at")) < STALE_AFTER:
                return data
        return None

    def journals(self, guild_id: int) -> list[dict]:
        self._migrate(guild_id)
        journals = [
            data for path in self.root.glob(f"{guild_id}_*.json")
            if (data := self._load(path))
        ]
        journals.sort(key=lambda data: data.get("started_at", ""))
        return journals

    async def add_evidence(
        self,
        guild: discord.Guild,
        actor_id: int,
        actor_is_bot: bool,
        event: str,
        target_id: int | None,
        assessment: dict,
        resource_channel_id: int | None = None,
    ) -> None:
        await self.add_evidence_batch(
            guild, actor_id, actor_is_bot,
            [(event, target_id, resource_channel_id, assessment, None)],
        )

    async def add_evidence_batch(
        self,
        guild: discord.Guild,
        actor_id: int,
        actor_is_bot: bool,
        observations: list[tuple[str, int | None, int | None, dict, int | None]],
    ) -> None:
        lock = self.locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            journal = self.read(guild.id, actor_id)
            finished = bool(journal) and journal.get("status") in FINISHED
            if not journal or journal.get("skipped") or (finished and _age(journal.get("finished_at")) > REOPEN_WINDOW):
                journal = {
                    "guild_id": guild.id,
                    "actor_id": actor_id,
                    "actor_is_bot": actor_is_bot,
                    "started_at": _now(),
                    "status": "detected",
                    "steps": {},
                    "cleaned": {"channels": 0, "roles": 0, "webhooks": 0, "messages": 0},
                    "evidence": {
                        "events": [], "channel_create": [], "role_create": [],
                        "webhook_create": [], "webhook_channels": {}, "event_ids": [],
                    },
                    "failures": [],
                }
            evidence = journal["evidence"]
            known = {int(value) for value in evidence.setdefault("event_ids", [])}
            new_types: set[str] = set()
            for event, target_id, resource_channel_id, assessment, event_id in observations:
                if event_id is not None:
                    if event_id in known:
                        continue
                    evidence["event_ids"].append(event_id)
                    known.add(event_id)
                new_types.add(event)
                evidence["events"].append(
                    {"type": event, "target_id": target_id, "at": _now(), "risk": assessment}
                )
                if event in CREATE_EVENTS and target_id:
                    ids = evidence.setdefault(event, [])
                    if target_id not in ids:
                        ids.append(target_id)
                if event == "webhook_create" and target_id and resource_channel_id:
                    evidence.setdefault("webhook_channels", {})[str(target_id)] = resource_channel_id
            if not new_types:
                return

            # New evidence re-opens exactly the steps it affects.
            steps = journal["steps"]
            if journal.get("status") in FINISHED:
                steps["source_restricted"] = False
            if new_types.intersection(CREATE_EVENTS):
                steps["evidence_resources_cleaned"] = False
            if new_types & NEEDS_RESTORE:
                steps["log_channel_restored"] = False
                steps["snapshot_restored"] = False
            if "message_spam" in new_types:
                steps["messages_cleaned"] = False
            journal.update(status="detected", attempts=0, updated_at=_now())
            self._write(journal)

    async def respond(
        self, guild: discord.Guild, actor_id: int, actor_is_bot: bool,
        *, restriction: str | None = None,
    ) -> dict:
        lock = self.locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            journal = self.read(guild.id, actor_id)
            if not journal or journal.get("status") == "complete":
                return {"status": "missing"}
            if journal.get("status") == "failed":
                return journal
            config = self.settings.get(guild.id)
            action = raid_action(config, actor_id)
            member = guild.get_member(actor_id) if config.get("trusted_role_ids") else None
            if (action == "alert" or actor_id == getattr(guild, "owner_id", None)
                    or any(role.id in config["trusted_role_ids"] for role in getattr(member, "roles", ()))):
                journal.update(status="complete", finished_at=_now(), skipped=True)
                self._write(journal)
                return journal
            attempts = journal.get("attempts", 0)
            last_activity = journal.get("updated_at") or journal.get("started_at")
            if attempts >= MAX_ATTEMPTS or _age(last_activity) > STALE_AFTER:
                journal.update(status="failed", finished_at=_now())
                self._write(journal)
                return journal
            journal["attempts"] = attempts + 1
            journal["status"] = "running"
            if not any(e["type"] in NEEDS_RESTORE for e in journal["evidence"]["events"]):
                journal["steps"].update(log_channel_restored=True, snapshot_restored=True)
            journal.setdefault("cleaned", {"channels": 0, "roles": 0, "webhooks": 0, "messages": 0})
            self._write(journal)

            if not journal["steps"].get("source_restricted"):
                if actor_is_bot:
                    result = restriction or await restrict_bot(guild, actor_id, action)
                    journal["restriction"] = result
                    journal["steps"]["source_restricted"] = result in ("kicked", "banned", "absent")
                    if not journal["steps"]["source_restricted"]:
                        journal["failures"].append(f"{action}:{result}")
                else:
                    failure_count = len(journal["failures"])
                    await self._revoke_dangerous_roles(guild, actor_id, journal)
                    journal["steps"]["source_restricted"] = len(journal["failures"]) == failure_count
                self._write(journal)

            # Remove only resources proven to have been created by this source
            # before applying the snapshot; this clears junk without touching
            # unrelated channels created by administrators.
            if not journal["steps"].get("evidence_resources_cleaned"):
                failure_count = len(journal["failures"])
                try:
                    await self._clean_evidence(guild, journal)
                except Exception as exc:
                    log.exception("Evidence cleanup failed in guild %s", guild.id)
                    journal["failures"].append(f"evidence_cleanup:{type(exc).__name__}")
                journal["steps"]["evidence_resources_cleaned"] = len(journal["failures"]) == failure_count
                self._write(journal)

            # Restore the private log channel before slower full restoration.
            if not journal["steps"].get("log_channel_restored"):
                config = self.settings.get(guild.id)
                try:
                    log_result = await self.backups.restore(guild, config, log_channel_only=True)
                    self.settings.save()
                    journal["log_restore"] = log_result
                    log_channel = guild.get_channel(config.get("log_channel_id")) if config.get("log_channel_id") else None
                    if log_channel is None:
                        log_channel = guild.get_channel(config["setup_channel_id"]) if config.get("setup_channel_id") else None
                        if log_channel is not None:
                            config["log_channel_id"] = log_channel.id
                            config["setup_channel_id"] = log_channel.id
                            self.settings.save()
                    if log_channel is None:
                        try:
                            log_channel = await guild.create_text_channel(
                                "logs",
                                overwrites={
                                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                                    discord.Object(id=guild.owner_id): discord.PermissionOverwrite(
                                        view_channel=True, send_messages=True, read_message_history=True
                                    ),
                                    **({guild.me: discord.PermissionOverwrite(
                                        view_channel=True, send_messages=True, read_message_history=True, embed_links=True
                                    )} if guild.me else {}),
                                },
                                reason="Anti-raid recovery log fallback",
                            )
                            config["log_channel_id"] = log_channel.id
                            config["setup_channel_id"] = log_channel.id
                            self.settings.save()
                            journal["log_restore"]["fallback"] = True
                        except (discord.Forbidden, discord.HTTPException) as exc:
                            journal["failures"].append(f"restore:log_fallback:{type(exc).__name__}")
                    journal["steps"]["log_channel_restored"] = log_channel is not None
                    if not journal["steps"]["log_channel_restored"]:
                        journal["failures"].append("restore:log_channel_incomplete")
                except Exception as exc:
                    journal["failures"].append(f"restore:log_channel:{type(exc).__name__}")
                self._write(journal)

            if not journal["steps"].get("snapshot_restored"):
                try:
                    restore = await self.backups.restore(
                        guild, self.settings.get(guild.id), log_channel_only=False
                    )
                    self.settings.save()
                except Exception as exc:
                    log.exception("Full snapshot restore failed in guild %s", guild.id)
                    restore = {"status": "error", "created": 0, "updated": 0, "failed": 1}
                    journal["failures"].append(f"restore:{type(exc).__name__}")
                journal["restore"] = restore
                # A partial restore is not replayed: doing so would overwrite
                # later legitimate changes again.
                if restore.get("status") == "ok":
                    journal["steps"]["snapshot_restored"] = True
                    if restore.get("failed", 0):
                        journal["failures"].append(f"restore:partial:{restore['failed']}")
                else:
                    journal["failures"].append("restore:no_usable_snapshot")
                self._write(journal)

            # Message history scans can be slower and are not needed to get
            # deleted server structure back. Start this phase after restore.
            if not journal["steps"].get("messages_cleaned"):
                try:
                    await self._clean_messages(guild, actor_id, journal)
                except Exception as exc:
                    log.exception("Message cleanup failed in guild %s", guild.id)
                    journal["failures"].append(f"message_cleanup:{type(exc).__name__}")
                self._write(journal)

            required_steps = (
                "source_restricted", "evidence_resources_cleaned", "log_channel_restored",
                "snapshot_restored", "messages_cleaned",
            )
            if all(journal["steps"].get(step) for step in required_steps):
                journal["status"] = "complete"
            elif journal["attempts"] >= MAX_ATTEMPTS:
                journal["status"] = "failed"
                log.error("Recovery gave up for actor %s in guild %s", actor_id, guild.id)
            else:
                journal["status"] = "pending"
            journal["failures"] = journal["failures"][-50:]
            journal["finished_at"] = _now()
            self._write(journal)
            return journal

    async def _revoke_dangerous_roles(self, guild: discord.Guild, actor_id: int, journal: dict) -> None:
        member = guild.get_member(actor_id)
        if member is None or member.id == guild.owner_id or guild.me is None:
            journal["failures"].append("source_restriction:human_not_manageable")
            return
        for role in list(member.roles):
            if role.is_default() or role.managed or role >= guild.me.top_role:
                continue
            dangerous = role.permissions.administrator or any(
                getattr(role.permissions, key, False)
                for key in (
                    "manage_guild", "manage_channels", "manage_roles", "manage_webhooks",
                    "ban_members", "kick_members",
                )
            )
            if dangerous:
                try:
                    await member.remove_roles(role, reason="Anti-raid: correlated destructive activity")
                except (discord.Forbidden, discord.HTTPException) as exc:
                    journal["failures"].append(f"revoke_role:{role.id}:{type(exc).__name__}")

    async def remove_channel(self, guild, actor_id, channel_id, *, urgent=False):
        """Share a deletion between urgent containment and journal recovery."""
        key = (guild.id, actor_id, channel_id)
        now = time.monotonic()
        while self.channel_results:
            oldest = next(iter(self.channel_results))
            if now - self.channel_results[oldest][0] < 120:
                break
            self.channel_results.pop(oldest)
        if key in self.channel_results:
            return self.channel_results[key][1]
        if key in self.channel_jobs:
            return await asyncio.shield(self.channel_jobs[key])

        async def remove():
            async with self.channel_slots:
                config = self.settings.get(guild.id)
                if (raid_action(config, actor_id) == "alert"
                        or channel_id in (config.get("setup_channel_id"), config.get("log_channel_id"))):
                    return "protected"
                channel = guild.get_channel(channel_id)
                try:
                    if channel is None and urgent:
                        # The audit entry may precede the gateway channel cache.
                        channel = await guild.fetch_channel(channel_id)
                    if channel is None:
                        return "missing"
                    if (raid_action(config, actor_id) == "alert"
                            or channel.id in (config.get("setup_channel_id"), config.get("log_channel_id"))):
                        return "protected"
                    await channel.delete(reason="Anti-raid: confirmed attacker-created channel")
                    return "removed"
                except discord.NotFound:
                    return "missing"
                except discord.HTTPException as exc:
                    return type(exc).__name__

        async def run():
            try:
                result = await remove()
                if result in ("removed", "Forbidden"):
                    self.channel_results[key] = (time.monotonic(), result)
                return result
            finally:
                self.channel_jobs.pop(key, None)

        job = self.channel_jobs[key] = asyncio.create_task(run())
        return await asyncio.shield(job)

    async def _clean_evidence(self, guild: discord.Guild, journal: dict) -> None:
        evidence = journal["evidence"]
        semaphore = asyncio.Semaphore(3)

        async def delete_channel(channel_id: int) -> None:
            completed = journal.setdefault("deleted_channel_ids", [])
            if channel_id in completed:
                return
            result = await self.remove_channel(guild, journal["actor_id"], channel_id)
            if result == "removed":
                completed.append(channel_id)
                journal["cleaned"]["channels"] += 1
            elif result not in ("missing", "protected"):
                journal["failures"].append(f"channel:{channel_id}:{result}")

        async def delete_role(role_id: int) -> None:
            role = guild.get_role(int(role_id))
            if role is None or role.is_default() or role.managed:
                return
            async with semaphore:
                try:
                    await role.delete(reason="Anti-raid: confirmed attacker-created role")
                    journal["cleaned"]["roles"] += 1
                except (discord.Forbidden, discord.HTTPException) as exc:
                    journal["failures"].append(f"role:{role_id}:{type(exc).__name__}")

        await asyncio.gather(
            *(delete_channel(value) for value in evidence.get("channel_create", [])),
            *(delete_role(value) for value in evidence.get("role_create", [])),
        )
        webhook_ids = {int(value) for value in evidence.get("webhook_create", [])}
        if webhook_ids:
            created_channel_ids = {int(value) for value in evidence.get("channel_create", [])}
            channel_ids = {
                int(channel_id)
                for channel_id in evidence.get("webhook_channels", {}).values()
            }
            if not channel_ids:
                journal["failures"].append("webhooks:channel_unknown")
            for channel_id in channel_ids:
                channel = guild.get_channel(channel_id)
                if channel is None:
                    if channel_id in created_channel_ids:
                        continue
                    journal["failures"].append(f"webhooks:{channel_id}:channel_missing")
                    continue
                try:
                    hooks = await channel.webhooks()
                    for webhook in hooks:
                        if (webhook.id in webhook_ids and webhook.type == discord.WebhookType.incoming
                                and not is_whitelisted(self.settings.get(guild.id), webhook.id)):
                            await webhook.delete(reason="Anti-raid: confirmed attacker-created webhook")
                            journal["cleaned"]["webhooks"] += 1
                except (discord.Forbidden, discord.HTTPException) as exc:
                    journal["failures"].append(f"webhooks:{channel.id}:{type(exc).__name__}")

    async def _clean_messages(self, guild: discord.Guild, actor_id: int, journal: dict) -> None:
        # Cleanup is limited to messages authored by the confirmed attacker and
        # to the API's recent-history window; never mass-delete by content.
        # Missing permissions are recorded once and not retried.
        semaphore = asyncio.Semaphore(2)
        retry = False

        async def clean_channel(channel) -> None:
            nonlocal retry
            async with semaphore:
                try:
                    async for message in channel.history(limit=500):
                        if message.author.id != actor_id:
                            continue
                        try:
                            await message.delete()
                            journal["cleaned"]["messages"] += 1
                        except discord.NotFound:
                            pass
                        except discord.Forbidden:
                            journal["failures"].append(f"message:{channel.id}:forbidden")
                            return
                        except discord.HTTPException:
                            retry = True
                            journal["failures"].append(f"message:{channel.id}:{message.id}:delete_failed")
                except (discord.Forbidden, discord.NotFound) as exc:
                    journal["failures"].append(f"message_history:{channel.id}:{type(exc).__name__}")
                except discord.HTTPException as exc:
                    retry = True
                    journal["failures"].append(f"message_history:{channel.id}:{type(exc).__name__}")

        channels = [*guild.text_channels, *guild.voice_channels]
        await asyncio.gather(*(clean_channel(channel) for channel in channels))
        journal["steps"]["messages_cleaned"] = not retry
