from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass


WEIGHTS = {
    "channel_create": 3,
    "channel_delete": 4,
    "channel_update": 2,
    "role_update": 2,
    "role_create": 2,
    "role_delete": 4,
    "webhook_create": 3,
    "guild_update": 3,
    "message_spam": 9,
}


@dataclass(frozen=True)
class RiskAssessment:
    level: str
    score: int
    confidence: float
    reasons: tuple[str, ...]
    should_defend: bool


class ThreatAssessor:
    """Correlate administrative actions per guild and actor over a short window."""

    def __init__(self, window_seconds: float = 8.0) -> None:
        self.window_seconds = window_seconds
        self.events: dict[tuple[int, int], deque[tuple[float, str]]] = defaultdict(deque)
        self.deletions: dict[tuple[int, int], deque[tuple[float, str]]] = defaultdict(deque)

    def observe(
        self,
        guild_id: int,
        actor_id: int,
        event_type: str,
        *,
        actor_is_bot: bool,
        is_owner: bool = False,
        trusted: bool = False,
        non_self_channel_delete: bool = False,
        now: float | None = None,
    ) -> RiskAssessment:
        now = time.monotonic() if now is None else now
        key = (guild_id, actor_id)
        events = self.events[key]
        while events and now - events[0][0] > self.window_seconds:
            events.popleft()
        events.append((now, event_type))
        deletions = self.deletions[key]
        while deletions and now - deletions[0][0] > 60.0:
            deletions.popleft()
        if event_type in ("channel_delete", "role_delete"):
            deletions.append((now, event_type))
        counts: dict[str, int] = defaultdict(int)
        for _, kind in events:
            counts[kind] += 1
        score = sum(WEIGHTS.get(kind, 0) for _, kind in events)
        # Repeated operations accelerate the score, especially in a tight burst.
        score += sum(max(0, count - 1) * 2 for count in counts.values())
        if len(counts) >= 2:
            score += min(4, len(counts) * 2)
        reasons = tuple(
            f"{kind}×{count} ({WEIGHTS.get(kind, 0)} each)" for kind, count in sorted(counts.items())
        )
        if trusted or is_owner:
            score = max(0, score - 6)
            reasons += ("trusted actor discount",)
        extended_deletion_count = len(deletions)
        sustained_deletion_burst = extended_deletion_count >= 3
        if sustained_deletion_burst:
            reasons += (f"{extended_deletion_count} channel/role deletions within 60 seconds",)
        rapid_channel_burst = actor_is_bot and sum(
            1 for timestamp, kind in events if kind == "channel_create" and now - timestamp <= 2.0
        ) >= 3
        if rapid_channel_burst:
            reasons += ("3+ channels created by the same bot within 2 seconds",)
        if non_self_channel_delete:
            reasons += ("bot deleted a channel not observed as created by that bot",)
        threshold = 9 if actor_is_bot else 13
        hard_human_deletion_burst = sustained_deletion_burst and not actor_is_bot
        should_defend = hard_human_deletion_burst or (
            not (trusted or is_owner) and (
                sustained_deletion_burst or rapid_channel_burst or non_self_channel_delete
                or (score >= threshold and (actor_is_bot or len(counts) >= 3))
            )
        )
        confidence = min(0.98, 0.35 + score / 25 + (0.12 if len(counts) >= 2 else 0))
        if rapid_channel_burst:
            confidence = max(confidence, 0.9)
        if sustained_deletion_burst:
            confidence = max(confidence, 0.9)
        if non_self_channel_delete:
            confidence = max(confidence, 0.98)
        if trusted or is_owner:
            confidence = max(0.1, confidence - 0.3)
        level = "critical" if should_defend and confidence >= 0.8 else "high" if should_defend else "elevated" if score >= 5 else "low"
        return RiskAssessment(level, score, round(confidence, 2), reasons, should_defend)
