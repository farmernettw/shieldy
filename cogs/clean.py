from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from core.texts import TextCatalog
from core.ui import confirm_operation, make_embed, owner_only

_TEXT = TextCatalog(Path("locales/zh_TW.json"))
log = logging.getLogger("anti_raid.clean")


class CleanCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name=_TEXT.get("clean.command_name"), description=_TEXT.get("clean.command_description"))
    @app_commands.describe(bot_id="機器人 User ID")
    @app_commands.guild_only()
    async def clean(self, interaction: discord.Interaction, bot_id: str) -> None:
        texts = self.bot.texts
        if not owner_only(interaction):
            return await interaction.response.send_message(
                embed=make_embed(texts.get("clean.permission_title"), texts.get("clean.permission_owner"), discord.Color.red()),
                ephemeral=True,
            )
        config = self.bot.settings.get(interaction.guild_id)
        if not config.get("enabled", False):
            return await interaction.response.send_message(
                embed=make_embed(texts.get("clean.title"), texts.get("clean.not_enabled")), ephemeral=True
            )
        try:
            target_id = int(bot_id)
            if target_id <= 0:
                raise ValueError
        except ValueError:
            return await interaction.response.send_message(
                embed=make_embed(texts.get("clean.title"), texts.get("clean.invalid_id"), discord.Color.red()),
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        try:
            # Audit Log entries identify which channels this bot created. Never
            # infer ownership from channel names, so unrelated channels survive.
            owned_ids: set[int] = set()
            async for entry in guild.audit_logs(limit=500, action=discord.AuditLogAction.channel_create):
                if entry.user_id == target_id and entry.target is not None:
                    owned_ids.add(entry.target.id)
            candidates = [channel for channel in guild.channels if channel.id in owned_ids]
        except (discord.Forbidden, discord.HTTPException):
            log.exception("Could not read channel creation audit log in guild %s", guild.id)
            return await interaction.followup.send(
                embed=make_embed(texts.get("clean.title"), texts.get("clean.audit_failed"), discord.Color.red()),
                ephemeral=True,
            )

        if candidates and not await confirm_operation(
            interaction, texts.get("clean.confirm", bot_id=target_id, count=len(candidates))
        ):
            return
        semaphore = asyncio.Semaphore(3)
        deleted = 0
        failed = 0

        async def remove(channel: discord.abc.GuildChannel) -> None:
            nonlocal deleted, failed
            async with semaphore:
                try:
                    await channel.delete(reason=texts.get("clean.reason", bot_id=target_id))
                    deleted += 1
                except (discord.Forbidden, discord.HTTPException):
                    failed += 1

        await asyncio.gather(*(remove(channel) for channel in candidates))
        await interaction.followup.send(
            embed=make_embed(
                texts.get("clean.done_title"),
                texts.get("clean.done", bot_id=target_id, found=len(candidates), deleted=deleted, failed=failed),
                discord.Color.green() if failed == 0 else discord.Color.orange(),
            ),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CleanCog(bot))
