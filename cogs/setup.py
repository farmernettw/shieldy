from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import discord
from discord.ext import commands

from core.texts import TextCatalog
from core.ui import make_embed, owner_only

log = logging.getLogger("anti_raid.setup")
_TEXT = TextCatalog(Path("locales/zh_TW.json"))


class ExternalAppsView(discord.ui.View):
    def __init__(self, cog: "SetupCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.disable_external.label = cog.bot.texts.get("setup.button_disable_external")
        self.activate.label = cog.bot.texts.get("setup.button_activate")

    @discord.ui.button(
        label=_TEXT.get("setup.button_disable_external"),
        style=discord.ButtonStyle.danger,
        custom_id="setup:disable_external_apps",
    )
    async def disable_external(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        texts = self.cog.bot.texts
        if not owner_only(interaction):
            return await interaction.response.send_message(
                embed=make_embed(texts.get("setup.permission_title"), texts.get("setup.permission_owner"), discord.Color.red()),
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        success = failed = 0
        for channel in list(guild.text_channels):
            overwrite = channel.overwrites_for(guild.default_role)
            if overwrite.use_external_apps is False:
                success += 1
                continue
            overwrite.use_external_apps = False
            try:
                await channel.set_permissions(
                    guild.default_role,
                    overwrite=overwrite,
                    reason=texts.get("setup.reason_disable_external"),
                )
                success += 1
                await asyncio.sleep(0.15)
            except (discord.Forbidden, discord.HTTPException):
                failed += 1

        result = make_embed(
            texts.get("setup.result_title"),
            texts.get("setup.result", success=success, failed=failed),
            discord.Color.green() if failed == 0 else discord.Color.orange(),
        )
        await interaction.followup.send(embed=result, ephemeral=True)

    @discord.ui.button(
        label=_TEXT.get("setup.button_activate"),
        style=discord.ButtonStyle.success,
        custom_id="setup:activate_protection",
    )
    async def activate(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        texts = self.cog.bot.texts
        if not owner_only(interaction):
            return await interaction.response.send_message(
                embed=make_embed(
                    texts.get("setup.permission_title"), texts.get("setup.permission_owner"), discord.Color.red()
                ),
                ephemeral=True,
            )
        config = self.cog.bot.settings.get(interaction.guild_id)
        if config.get("enabled"):
            return await interaction.response.send_message(
                embed=make_embed(texts.get("setup.activation_title"), texts.get("setup.already_enabled")),
                ephemeral=True,
            )
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = interaction.guild.get_channel(config.get("setup_channel_id")) or interaction.channel
        try:
            await self.cog.bot.backups.snapshot(
                interaction.guild, {channel.id: texts.get("setup.log_channel_name")}
            )
            if channel.name != texts.get("setup.log_channel_name"):
                await channel.edit(
                    name=texts.get("setup.log_channel_name"), reason=texts.get("setup.reason_enable")
                )
        except Exception:
            log.exception("Could not activate protection in guild %s", interaction.guild_id)
            await interaction.followup.send(
                embed=make_embed(
                    texts.get("setup.activation_failed_title"),
                    texts.get("setup.activation_failed"),
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
            return

        config["enabled"] = True
        config["initialized"] = True
        config["setup_channel_id"] = channel.id
        config["setup_message_id"] = interaction.message.id if interaction.message else config.get("setup_message_id")
        if not config.get("log_channel_id"):
            config["log_channel_id"] = channel.id
        self.cog.bot.settings.save()
        raid_cog = self.cog.bot.get_cog("BotRaidCog")
        if raid_cog is not None:
            await raid_cog.prime_bot_inviters(interaction.guild, config)
            await raid_cog.prime_bot_channel_creators(interaction.guild, config)
        if interaction.message:
            activated = ExternalAppsView(self.cog)
            activated.activate.disabled = True
            try:
                await interaction.message.edit(view=activated)
            except discord.HTTPException:
                pass
        await interaction.followup.send(
            embed=make_embed(
                texts.get("setup.activation_title"),
                texts.get("setup.activation_success"),
                discord.Color.green(),
            ),
            ephemeral=True,
        )


class SetupCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._guild_locks: dict[int, asyncio.Lock] = {}

    async def cog_load(self) -> None:
        self.bot.add_view(ExternalAppsView(self))

    async def initialize_guild(self, guild: discord.Guild) -> None:
        lock = self._guild_locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            await self._initialize_guild(guild)

    async def _initialize_guild(self, guild: discord.Guild) -> None:
        texts = self.bot.texts
        config = self.bot.settings.get(guild.id)
        setup_id = config.get("setup_channel_id")
        channel = guild.get_channel(setup_id) if setup_id else None
        if channel is None and config.get("enabled") and self.bot.backups.exists(guild.id):
            # A custom alert destination must never become the private setup channel.
            private = {**config, "log_channel_id": setup_id}
            await self.bot.backups.restore(guild, private, log_channel_only=True)
            restored_id = private.get("setup_channel_id")
            if restored_id and guild.get_channel(restored_id):
                config["setup_channel_id"] = restored_id
                if config.get("log_channel_id") == setup_id:
                    config["log_channel_id"] = restored_id
                self.bot.settings.save()
                return

        if channel is None:
            name = texts.get("setup.log_channel_name") if config.get("enabled") else texts.get("setup.channel_name")
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                discord.Object(id=guild.owner_id): discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True
                ),
                guild.me: discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True, embed_links=True
                ),
            }
            try:
                channel = await guild.create_text_channel(
                    name, overwrites=overwrites, reason=texts.get("setup.reason_create")
                )
            except discord.HTTPException:
                log.warning("Could not create setup channel in guild %s", guild.id)
                return
            config["setup_channel_id"] = channel.id
            if config.get("enabled"):
                if config.get("log_channel_id") == setup_id:
                    config["log_channel_id"] = channel.id
            else:
                config["initialized"] = False
                config["setup_message_id"] = None
            self.bot.settings.save()
        else:
            config["setup_channel_id"] = channel.id
            self.bot.settings.save()

        if not config.get("initialized") or not config.get("setup_message_id"):
            try:
                message = await channel.send(
                    embed=make_embed(texts.get("setup.title"), texts.get("setup.description")),
                    view=ExternalAppsView(self),
                )
                config["initialized"] = True
                config["setup_message_id"] = message.id
                self.bot.settings.save()
            except discord.HTTPException:
                log.warning("Could not send setup message in guild %s", guild.id)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.initialize_guild(guild)

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        await self.initialize_guild(guild)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SetupCog(bot))
