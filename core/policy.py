from __future__ import annotations


def is_whitelisted(config: dict, *user_ids: int | None) -> bool:
    configured = {int(value) for value in config.get("whitelist_ids", []) if str(value).isdigit()}
    return any(user_id is not None and user_id in configured for user_id in user_ids)
