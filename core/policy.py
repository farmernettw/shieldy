from __future__ import annotations


def is_whitelisted(config: dict, *user_ids: int | None) -> bool:
    configured = {int(value) for value in config.get("whitelist_ids", []) if str(value).isdigit()}
    return any(user_id is not None and user_id in configured for user_id in user_ids)


def raid_action(config: dict, actor_id: int) -> str:
    """Unknown policies and exempt actors can never trigger enforcement."""
    if (not config.get("enabled", False) or not config.get("authorized", True)
            or is_whitelisted(config, actor_id) or actor_id in config.get("trusted_user_ids", [])):
        return "alert"
    action = config.get("authorized_action", "ban_pair")
    return action if action in ("kick_bot", "ban_bot", "ban_pair") else "alert"
