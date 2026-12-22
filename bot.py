from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv

from core.settings import GuildSettings
from core.texts import TextCatalog
from core.backups import BackupStore
from core.recovery import RecoveryCoordinator

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
TEXTS = TextCatalog(Path("locales/zh_TW.json"))
if not TOKEN:
    raise RuntimeError(TEXTS.get("startup.missing_token"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("anti_raid")


class AntiRaidBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.moderation = True
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.settings = GuildSettings(Path("data/guilds.json"))
        self.texts = TEXTS
        self.backups = BackupStore(Path("data/backups"))
        self.recovery = RecoveryCoordinator(Path("data/recovery"), self.backups, self.settings)

    async def setup_hook(self) -> None:
        for path in sorted(Path("cogs").glob("*.py")):
            if path.name.startswith("_"):
                continue
            await self.load_extension(f"cogs.{path.stem}")
        try:
            await self.tree.sync()
        except discord.HTTPException:
            log.exception("Slash command sync failed")


bot = AntiRaidBot()


async def main() -> None:
    async with bot:
        try:
            await bot.start(TOKEN)
        except discord.LoginFailure:
            log.error(bot.texts.get("startup.invalid_token"))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
