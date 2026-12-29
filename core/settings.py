from __future__ import annotations

import json
import copy
from pathlib import Path

DEFAULTS = {
    "initialized": False,
    "setup_channel_id": None,
    "setup_message_id": None,
    "enabled": False,
    "authorized": True,
    "unauthorized": True,
    "spam": True,
    "strictness": "Medium",
    "spam_action": "timeout",
    "unauthorized_action": "kick_invoker",
    "authorized_action": "ban_pair",
    "kick_risky_bots": False,
    "log_channel_id": None,
    "bot_inviters": {},
    "bot_created_channels": {},
    "whitelist_ids": [],
    "trusted_user_ids": [],
    "trusted_role_ids": [],
}


class GuildSettings:
    """Small JSON settings store keyed by Discord guild ID."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._values: dict[int, dict] = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                self._values = {
                    int(key): {
                        **copy.deepcopy(DEFAULTS), **value,
                        "bot_inviters": value.get("bot_inviters", {}).copy(),
                        "bot_created_channels": value.get("bot_created_channels", {}).copy(),
                        "whitelist_ids": list(value.get("whitelist_ids", [])),
                        "trusted_user_ids": list(value.get("trusted_user_ids", [])),
                        "trusted_role_ids": list(value.get("trusted_role_ids", [])),
                    }
                    for key, value in raw.items()
                }
            except (ValueError, OSError, TypeError, AttributeError) as exc:
                raise RuntimeError(f"Cannot load {path}. Repair the settings file before starting.") from exc

    def get(self, guild_id: int) -> dict:
        if guild_id not in self._values:
            self._values[guild_id] = copy.deepcopy(DEFAULTS)
            self.save()
        value = self._values[guild_id]
        # Migrate the previous panel's less specific option values.
        if value.get("unauthorized_action") == "kick":
            value["unauthorized_action"] = "kick_invoker"
            self.save()
        elif value.get("unauthorized_action") == "ban":
            value["unauthorized_action"] = "ban_app"
            self.save()
        return value

    def update(self, guild_id: int, **changes) -> None:
        config = self.get(guild_id)
        previous = config.copy()
        config.update(changes)
        try:
            self.save()
        except OSError:
            config.clear()
            config.update(previous)
            raise

    def save(self) -> None:
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({str(key): value for key, value in self._values.items()}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(self.path)
