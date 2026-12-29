from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.texts import TextCatalog
from core.ui import confirm_operation, make_embed, owner_only

_TEXT = TextCatalog(Path("locales/zh_TW.json"))
log = logging.getLogger("anti_raid.backup_cog")


def backup_embed(bot: commands.Bot, guild: discord.Guild) -> discord.Embed:
    texts = bot.texts
    backup = bot.backups.load(guild.id)
    result = make_embed(texts.get("backup.title"))
    result.add_field(
        name=texts.get("backup.updated_at"),
        value=backup.get("created_at", texts.get("backup.never")) if backup else texts.get("backup.never"),
        inline=False,
    )
    if backup:
        result.add_field(name=texts.get("backup.roles_count"), value=str(len(backup.get("roles", []))))
        result.add_field(name=texts.get("backup.channels_count"), value=str(len(backup.get("channels", []))))
    else:
        result.description = texts.get("backup.no_backup")
    return result


class BackupPanelView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.update_backup.label = bot.texts.get("backup.button_update")
        self.restore_backup.label = bot.texts.get("backup.button_restore")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not owner_only(interaction) or interaction.guild_id != self.guild_id:
            await interaction.response.send_message(
                embed=make_embed(
                    self.bot.texts.get("backup.permission_title"),
                    self.bot.texts.get("backup.permission_owner"),
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Update backup", style=discord.ButtonStyle.primary)
    async def update_backup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        channel_id = self.bot.settings.get(guild.id).get("setup_channel_id")
        names = {channel_id: "logs"} if channel_id else {}
        try:
            data = await self.bot.backups.snapshot(guild, names)
        except Exception:
            log.exception("Could not update backup for guild %s", guild.id)
            return await interaction.followup.send(
                embed=make_embed(
                    self.bot.texts.get("backup.title"),
                    self.bot.texts.get("backup.operation_failed"),
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
        await interaction.followup.send(
            embed=make_embed(
                self.bot.texts.get("backup.update_done_title"),
                self.bot.texts.get(
                    "backup.update_done", roles=len(data["roles"]), channels=len(data["channels"])
                ),
                discord.Color.green(),
            ),
            ephemeral=True,
        )
        if interaction.message:
            await interaction.message.edit(embed=backup_embed(self.bot, guild), view=self)

    @discord.ui.button(label="Restore backup", style=discord.ButtonStyle.danger)
    async def restore_backup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await confirm_operation(interaction, self.bot.texts.get("backup.restore_confirm")):
            return
        try:
            result = await self.bot.backups.restore(
                interaction.guild, self.bot.settings.get(interaction.guild_id)
            )
            self.bot.settings.save()
        except Exception:
            log.exception("Could not restore backup for guild %s", interaction.guild_id)
            return await interaction.followup.send(
                embed=make_embed(
                    self.bot.texts.get("backup.title"),
                    self.bot.texts.get("backup.operation_failed"),
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
        if result["status"] == "missing":
            description = self.bot.texts.get("backup.restore_missing")
            color = discord.Color.red()
        else:
            description = self.bot.texts.get(
                "backup.restore_done",
                created=result["created"],
                updated=result["updated"],
                failed=result["failed"],
            )
            color = discord.Color.green() if result["failed"] == 0 else discord.Color.orange()
        await interaction.followup.send(
            embed=make_embed(self.bot.texts.get("backup.restore_done_title"), description, color),
            ephemeral=True,
        )
        if interaction.message:
            await interaction.message.edit(embed=backup_embed(self.bot, interaction.guild), view=self)


class BackupCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.snapshot_loop.start()

    async def cog_unload(self) -> None:
        self.snapshot_loop.cancel()

    @tasks.loop(hours=1)
    async def snapshot_loop(self) -> None:
        for guild in list(self.bot.guilds):
            config = self.bot.settings.get(guild.id)
            if not config.get("enabled", False):
                continue
            journal = self.bot.recovery.read(guild.id)
            if journal and journal.get("status") != "complete":
                continue
            try:
                backup = self.bot.backups.load(guild.id)
                if backup:
                    created_at = datetime.fromisoformat(backup["created_at"])
                    if created_at.tzinfo is None:
                        created_at = created_at.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) - created_at < timedelta(days=1):
                        continue
                log_id = config.get("setup_channel_id")
                names = {log_id: "logs"} if log_id else {}
                await self.bot.backups.snapshot(guild, names)
            except Exception:
                log.exception("Periodic snapshot failed for guild %s", guild.id)
            await asyncio.sleep(0.15)

    @snapshot_loop.before_loop
    async def before_snapshot_loop(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(
        name=_TEXT.get("backup.command_name"), description=_TEXT.get("backup.command_description")
    )
    @app_commands.guild_only()
    async def backup(self, interaction: discord.Interaction) -> None:
        if not owner_only(interaction):
            return await interaction.response.send_message(
                embed=make_embed(
                    self.bot.texts.get("backup.permission_title"),
                    self.bot.texts.get("backup.permission_owner"),
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
        if not self.bot.settings.get(interaction.guild_id).get("enabled", False):
            return await interaction.response.send_message(
                embed=make_embed(self.bot.texts.get("backup.title"), self.bot.texts.get("backup.not_enabled")),
                ephemeral=True,
            )
        await interaction.response.send_message(
            embed=backup_embed(self.bot, interaction.guild),
            view=BackupPanelView(self.bot, interaction.guild_id),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(BackupCog(bot))
