from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import discord

log = logging.getLogger("anti_raid.backups")
REASON = "Anti-raid backup restore"


class BackupStore:
    """Local JSON snapshots for roles, channels, and permission overwrites."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, guild_id: int) -> Path:
        return self.root / f"{guild_id}.json"

    def exists(self, guild_id: int) -> bool:
        return self.path_for(guild_id).is_file()

    async def snapshot(self, guild: discord.Guild, channel_names: dict[int, str] | None = None) -> dict:
        icon_data = None
        icon_captured = guild.icon is None
        if guild.icon is not None:
            try:
                icon_data = await guild.icon.read()
                icon_captured = True
            except discord.HTTPException:
                log.warning("Could not capture guild icon for guild %s", guild.id)
        return self.save_snapshot(guild, channel_names, icon_data=icon_data, icon_captured=icon_captured)

    def load(self, guild_id: int) -> dict | None:
        path = self.path_for(guild_id)
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                log.exception("Could not read current backup for guild %s; trying history", guild_id)
        history = self.root / "history" / str(guild_id)
        for archived in sorted(history.glob("*.json"), reverse=True):
            try:
                backup = json.loads(archived.read_text(encoding="utf-8"))
                self._write(guild_id, backup, archive=False)
                log.warning("Recovered guild %s backup from history file %s", guild_id, archived.name)
                return backup
            except (OSError, ValueError):
                log.exception("Could not read backup history file %s", archived)
        return None

    def save_snapshot(
        self, guild: discord.Guild, channel_names: dict[int, str] | None = None,
        *, icon_data: bytes | None = None, icon_captured: bool = False,
    ) -> dict:
        channel_names = channel_names or {}
        roles = []
        for role in guild.roles:
            roles.append(
                {
                    "id": role.id,
                    "name": role.name,
                    "permissions": role.permissions.value,
                    "colour": role.colour.value,
                    "hoist": role.hoist,
                    "mentionable": role.mentionable,
                    "position": role.position,
                    "managed": role.managed,
                    "default": role.is_default(),
                }
            )

        channels = [self._channel_snapshot(channel, channel_names) for channel in guild.channels]
        backup = {
            "version": 1,
            "guild_id": guild.id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "guild": {
                "name": guild.name,
                "verification_level": guild.verification_level.value,
                "default_notifications": guild.default_notifications.value,
                "explicit_content_filter": guild.explicit_content_filter.value,
                "afk_timeout": guild.afk_timeout,
                "icon_captured": icon_captured,
                "icon_data": base64.b64encode(icon_data).decode("ascii") if icon_data else None,
            },
            "roles": roles,
            "channels": channels,
            "restore_maps": {"roles": {}, "channels": {}},
        }
        self._write(guild.id, backup)
        return backup

    def _channel_snapshot(self, channel: discord.abc.GuildChannel, names: dict[int, str]) -> dict:
        overwrites = []
        for target, overwrite in channel.overwrites.items():
            allow, deny = overwrite.pair()
            overwrites.append(
                {
                    "id": target.id,
                    "target_type": 0 if isinstance(target, discord.Role) else 1,
                    "allow": allow.value,
                    "deny": deny.value,
                }
            )
        item = {
            "id": channel.id,
            "name": names.get(channel.id, channel.name),
            "type": channel.type.value,
            "position": channel.position,
            "category_id": channel.category_id,
            "overwrites": overwrites,
        }
        if isinstance(channel, discord.TextChannel):
            item.update(
                topic=channel.topic,
                nsfw=channel.nsfw,
                slowmode_delay=channel.slowmode_delay,
                default_auto_archive_duration=channel.default_auto_archive_duration,
                default_thread_slowmode_delay=channel.default_thread_slowmode_delay,
            )
        elif isinstance(channel, discord.VoiceChannel):
            item.update(
                bitrate=channel.bitrate,
                user_limit=channel.user_limit,
                rtc_region=str(channel.rtc_region) if channel.rtc_region else None,
                video_quality_mode=channel.video_quality_mode.value,
            )
        elif isinstance(channel, discord.StageChannel):
            item.update(
                bitrate=channel.bitrate,
                user_limit=channel.user_limit,
                rtc_region=str(channel.rtc_region) if channel.rtc_region else None,
                video_quality_mode=channel.video_quality_mode.value,
            )
        elif isinstance(channel, discord.ForumChannel):
            item.update(
                topic=channel.topic,
                nsfw=channel.nsfw,
                slowmode_delay=channel.slowmode_delay,
                default_auto_archive_duration=channel.default_auto_archive_duration,
                default_thread_slowmode_delay=channel.default_thread_slowmode_delay,
                default_sort_order=channel.default_sort_order.value if channel.default_sort_order else None,
                default_layout=channel.default_layout.value,
                available_tags=[
                    {"name": tag.name, "moderated": tag.moderated, "emoji": tag.emoji if isinstance(tag.emoji, str) else None}
                    for tag in channel.available_tags
                ],
            )
        return item

    def _write(self, guild_id: int, backup: dict, *, archive: bool = True) -> None:
        path = self.path_for(guild_id)
        temporary = path.with_suffix(".tmp")
        serialized = json.dumps(backup, ensure_ascii=False, indent=2)
        temporary.write_text(serialized, encoding="utf-8")
        temporary.replace(path)
        # Keep a small rolling history so a damaged or already-compromised
        # latest snapshot does not erase every recovery point.
        if not archive:
            return
        history = self.root / "history" / str(guild_id)
        history.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        archive = history / f"{stamp}.json"
        archive.write_text(serialized, encoding="utf-8")
        for old in sorted(history.glob("*.json"), reverse=True)[12:]:
            old.unlink(missing_ok=True)

    async def restore(
        self,
        guild: discord.Guild,
        settings: dict,
        *,
        log_channel_only: bool = False,
    ) -> dict[str, int | str]:
        backup = self.load(guild.id)
        if backup is None:
            return {"status": "missing", "created": 0, "updated": 0, "failed": 1}

        maps = backup.setdefault("restore_maps", {"roles": {}, "channels": {}})
        role_map = maps.setdefault("roles", {})
        channel_map = maps.setdefault("channels", {})
        result: dict[str, int | str] = {"status": "ok", "created": 0, "updated": 0, "failed": 0}
        if not log_channel_only and backup.get("guild"):
            guild_data = backup["guild"]
            try:
                guild_kwargs = {
                    "name": guild_data["name"],
                    "verification_level": discord.VerificationLevel(guild_data["verification_level"]),
                    "default_notifications": discord.NotificationLevel(guild_data["default_notifications"]),
                    "explicit_content_filter": discord.ContentFilter(guild_data["explicit_content_filter"]),
                    "afk_timeout": guild_data["afk_timeout"],
                    "reason": REASON,
                }
                if guild_data.get("icon_captured"):
                    encoded = guild_data.get("icon_data")
                    guild_kwargs["icon"] = base64.b64decode(encoded) if encoded else None
                await guild.edit(**guild_kwargs)
                result["updated"] += 1
            except (discord.Forbidden, discord.HTTPException, ValueError):
                result["failed"] += 1
        target_log_id = settings.get("log_channel_id")
        wanted_channels = backup["channels"]
        if log_channel_only:
            selected = next((item for item in wanted_channels if item["id"] == target_log_id), None)
            if selected is None:
                selected = next(
                    (item for item in wanted_channels
                     if item["name"] == "logs" and item["type"] in (0, 5)),
                    None,
                )
            wanted_channels = [selected] if selected else []
            if not wanted_channels:
                return {"status": "missing_log_snapshot", "created": 0, "updated": 0, "failed": 1}
            selected = wanted_channels[0]
            parent_id = selected.get("category_id")
            if parent_id:
                parent_data = next(
                    (item for item in backup["channels"] if item["id"] == parent_id), None
                )
                if parent_data:
                    wanted_channels = [parent_data, selected]

        needed_role_ids = {
            str(overwrite["id"])
            for channel in wanted_channels
            for overwrite in channel["overwrites"]
            if overwrite["target_type"] == 0
        }
        if not log_channel_only:
            needed_role_ids = {str(role["id"]) for role in backup["roles"]}

        for role_data in sorted(backup["roles"], key=lambda item: item["position"]):
            if str(role_data["id"]) not in needed_role_ids:
                continue
            old_id = int(role_data["id"])
            if role_data["default"]:
                role_map[str(old_id)] = guild.default_role.id
                try:
                    await guild.default_role.edit(
                        permissions=discord.Permissions(role_data["permissions"]), reason=REASON
                    )
                    result["updated"] += 1
                except (discord.Forbidden, discord.HTTPException):
                    result["failed"] += 1
                continue
            if role_data["managed"]:
                current_managed = guild.get_role(old_id)
                if current_managed:
                    role_map[str(old_id)] = current_managed.id
                else:
                    result["failed"] += 1
                continue

            mapped_id = int(role_map[str(old_id)]) if str(old_id) in role_map else old_id
            role = guild.get_role(mapped_id)
            if role is not None and role.managed:
                role = None
            try:
                if role is None:
                    role = await guild.create_role(
                        name=role_data["name"],
                        permissions=discord.Permissions(role_data["permissions"]),
                        colour=discord.Colour(role_data["colour"]),
                        hoist=role_data["hoist"],
                        mentionable=role_data["mentionable"],
                        reason=REASON,
                    )
                    result["created"] += 1
                else:
                    await role.edit(
                        name=role_data["name"],
                        permissions=discord.Permissions(role_data["permissions"]),
                        colour=discord.Colour(role_data["colour"]),
                        hoist=role_data["hoist"],
                        mentionable=role_data["mentionable"],
                        reason=REASON,
                    )
                    result["updated"] += 1
                role_map[str(old_id)] = role.id
                self._write(guild.id, backup, archive=False)
                await asyncio.sleep(0.12)
            except (discord.Forbidden, discord.HTTPException):
                result["failed"] += 1

        role_positions: dict[discord.Role, int] = {}
        if not log_channel_only and guild.me:
            ordered_roles = []
            for role_data in sorted(backup["roles"], key=lambda item: item["position"]):
                if role_data["default"]:
                    continue
                mapped = role_map.get(str(role_data["id"]))
                role = guild.get_role(int(mapped)) if mapped else None
                if role and not role.managed and role < guild.me.top_role:
                    ordered_roles.append(role)
            role_positions = {role: index + 1 for index, role in enumerate(ordered_roles)}
            if role_positions:
                try:
                    await guild.edit_role_positions(positions=role_positions, reason=REASON)
                except (discord.Forbidden, discord.HTTPException):
                    result["failed"] += 1

        for channel_data in sorted(
            wanted_channels,
            key=lambda item: (0 if item["type"] == discord.ChannelType.category.value else 1, item["position"]),
        ):
            old_id = int(channel_data["id"])
            mapped_id = int(channel_map[str(old_id)]) if str(old_id) in channel_map else old_id
            channel = guild.get_channel_or_thread(mapped_id)
            if channel is not None and channel.type.value != channel_data["type"]:
                channel = None
            overwrites, missing_overwrites = self._make_overwrites(
                guild, channel_data["overwrites"], role_map
            )
            result["failed"] += missing_overwrites
            parent_id = channel_data.get("category_id")
            parent_mapped = int(channel_map.get(str(parent_id), parent_id)) if parent_id else None
            category = guild.get_channel(parent_mapped) if parent_mapped else None
            kwargs = self._channel_kwargs(channel_data, category, overwrites)
            try:
                if channel is None:
                    channel = await self._create_channel(guild, channel_data, kwargs)
                    result["created"] += 1
                else:
                    await channel.edit(**kwargs, reason=REASON)
                    result["updated"] += 1
                channel_map[str(old_id)] = channel.id
                if old_id == target_log_id:
                    settings["log_channel_id"] = channel.id
                setup_channel_id = settings.get("setup_channel_id")
                if old_id == setup_channel_id or (
                    setup_channel_id is None
                    and channel_data["name"] == "logs"
                    and channel_data["type"] in (0, 5)
                ):
                    settings["setup_channel_id"] = channel.id
                # Persist ID remaps after each resource so a restart cannot
                # cause a second replacement to be created for the same item.
                self._write(guild.id, backup, archive=False)
                await asyncio.sleep(0.12)
            except (discord.Forbidden, discord.HTTPException, ValueError, TypeError):
                result["failed"] += 1

        self._write(guild.id, backup, archive=False)
        return result

    def _make_overwrites(self, guild: discord.Guild, data: list[dict], role_map: dict) -> tuple[dict, int]:
        result = {}
        missing = 0
        for item in data:
            target_id = int(item["id"])
            if item["target_type"] == 0:
                target_id = int(role_map.get(str(target_id), target_id))
                target = guild.get_role(target_id)
                if target is None:
                    missing += 1
                    continue
            else:
                target = discord.Object(id=target_id)
            result[target] = discord.PermissionOverwrite.from_pair(
                discord.Permissions(item["allow"]), discord.Permissions(item["deny"])
            )
        return result, missing

    def _channel_kwargs(self, item: dict, category, overwrites: dict) -> dict:
        kwargs = {
            "name": item["name"],
            "position": item["position"],
            "overwrites": overwrites,
        }
        if item["type"] != discord.ChannelType.category.value:
            kwargs["category"] = category
        if "topic" in item:
            kwargs.update(
                topic=item["topic"],
                nsfw=item["nsfw"],
                slowmode_delay=item["slowmode_delay"],
                default_auto_archive_duration=item["default_auto_archive_duration"],
                default_thread_slowmode_delay=item["default_thread_slowmode_delay"],
            )
        if "bitrate" in item:
            kwargs.update(
                bitrate=item["bitrate"],
                user_limit=item["user_limit"],
                rtc_region=item["rtc_region"],
                video_quality_mode=discord.VideoQualityMode(item["video_quality_mode"]),
            )
        if item["type"] in (discord.ChannelType.forum.value, getattr(discord.ChannelType, "media", discord.ChannelType.forum).value):
            kwargs.update(
                available_tags=[
                    discord.ForumTag(name=tag["name"], moderated=tag["moderated"], emoji=tag["emoji"])
                    for tag in item.get("available_tags", [])
                ],
                default_layout=discord.ForumLayoutType(item["default_layout"]),
            )
            if item.get("default_sort_order") is not None:
                kwargs["default_sort_order"] = discord.ForumOrderType(item["default_sort_order"])
        return kwargs

    async def _create_channel(self, guild: discord.Guild, item: dict, kwargs: dict):
        channel_type = item["type"]
        if channel_type == discord.ChannelType.category.value:
            return await guild.create_category(**kwargs, reason=REASON)
        if channel_type in (discord.ChannelType.text.value, discord.ChannelType.news.value):
            return await guild.create_text_channel(
                **kwargs, news=channel_type == discord.ChannelType.news.value, reason=REASON
            )
        if channel_type == discord.ChannelType.voice.value:
            return await guild.create_voice_channel(**kwargs, reason=REASON)
        if channel_type == discord.ChannelType.stage_voice.value:
            return await guild.create_stage_channel(**kwargs, reason=REASON)
        forum_type = discord.ChannelType.forum.value
        media_type = getattr(discord.ChannelType, "media", discord.ChannelType.forum).value
        if channel_type in (forum_type, media_type):
            kwargs["media"] = channel_type == media_type
            return await guild.create_forum(**kwargs, reason=REASON)
        raise ValueError(f"Unsupported channel type: {channel_type}")
