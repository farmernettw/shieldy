"""Short-lived evidence for burst detection and bounded Discord cleanup."""
import asyncio
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher

import discord


def signature(message) -> str:
    text = unicodedata.normalize("NFKC", message.content).casefold()
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = " ".join(text.split())
    if not text:
        text = " ".join(f"{a.filename}:{a.size}" for a in message.attachments)
    return text if len(text) <= 512 else text[:256] + text[-256:]


def similar(a: str, b: str, threshold: float) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or 2 * min(len(a), len(b)) < threshold * (len(a) + len(b)):
        return False
    if max(len(a), len(b)) <= 80:
        return SequenceMatcher(None, a, b, autojunk=False).ratio() >= threshold
    # Bounded linear work for long repetitive strings on the gateway event loop.
    left = Counter(zip(a, a[1:]))
    right = Counter(zip(b, b[1:]))
    return 2 * sum((left & right).values()) >= threshold * (len(a) + len(b) - 2)


class MessageCleaner:
    def __init__(self):
        self.slots = asyncio.Semaphore(5)

    async def delete(self, messages) -> tuple[int, int]:
        groups = defaultdict(list)
        for message in {m.id: m for m in messages}.values():
            groups[message.channel.id].append(message)

        async def remove(batch):
            async with self.slots:
                bulk = getattr(batch[0].channel, "delete_messages", None)
                if bulk and len(batch) > 1:
                    try:
                        await bulk(batch, reason="Anti-raid: confirmed message burst")
                        return len(batch)
                    except discord.Forbidden:
                        return 0
                    except discord.HTTPException as exc:
                        if exc.status not in (400, 404):
                            return 0
                removed = 0
                for message in batch:
                    try:
                        await message.delete()
                    except discord.NotFound:
                        pass
                    except discord.HTTPException:
                        continue
                    removed += 1
                return removed

        total = sum(map(len, groups.values()))
        removed = sum(await asyncio.gather(*(
            remove(group[i:i + 100]) for group in groups.values() for i in range(0, len(group), 100)
        )))
        return removed, total - removed
