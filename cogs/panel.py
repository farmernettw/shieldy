from __future__ import annotations

from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from core.texts import TextCatalog
from core.ui import make_embed, owner_only

# Discord command names/descriptions are registered at import time, so source them
# from JSON here too. Other display text is read from the bot's live text catalog.
_TEXT = TextCatalog(Path("locales/zh_TW.json"))


def panel_embed(bot: commands.Bot, guild: discord.Guild) -> discord.Embed:
    texts = bot.texts
    config = bot.settings.get(guild.id)
    result = make_embed(texts.get("panel.title"))
    result.add_field(
        name=texts.get("panel.enabled_badge"),
        value=texts.get("panel.status_enabled") if config.get("enabled") else texts.get("panel.status_disabled"),
        inline=True,
    )
    result.add_field(
        name=texts.get("panel.field_authorized"),
        value=texts.get("panel.enabled") if config["authorized"] else texts.get("panel.disabled"),
        inline=True,
    )
    result.add_field(
        name=texts.get("panel.field_unauthorized"),
        value=texts.get("panel.unauthorized_enabled") if config["unauthorized"] else texts.get("panel.disabled"),
        inline=True,
    )
    result.add_field(
        name=texts.get("panel.field_spam"),
        value=texts.get("panel.enabled") if config["spam"] else texts.get("panel.disabled"),
        inline=True,
    )
    result.add_field(name=texts.get("panel.field_strictness"), value=config["strictness"], inline=True)
    for setting, field in (
        ("spam_action", "field_spam_action"),
        ("unauthorized_action", "field_unauthorized_action"),
        ("authorized_action", "field_authorized_action"),
    ):
        value = config[setting]
        label = next(
            (item["label"] for item in texts.get(f"panel.actions.{setting.removesuffix('_action')}") if item["value"] == value),
            value,
        )
        result.add_field(name=texts.get(f"panel.{field}"), value=label, inline=True)
    log_channel_id = config.get("log_channel_id")
    log_channel = guild.get_channel(log_channel_id) if log_channel_id else None
    result.add_field(
        name=texts.get("panel.field_log_channel"),
        value=log_channel.mention if log_channel else texts.get("panel.default_log_channel"),
        inline=True,
    )
    whitelist = config.get("whitelist_ids", [])
    listed_ids = ", ".join(f"`{value}`" for value in whitelist[:8])
    if len(whitelist) > 8:
        listed_ids += f" …另有 {len(whitelist) - 8} 個"
    result.add_field(
        name=texts.get("panel.field_whitelist"),
        value=texts.get("panel.whitelist_summary", count=len(whitelist), ids=listed_ids or texts.get("panel.whitelist_empty")),
        inline=False,
    )
    result.set_footer(text=texts.get("panel.footer"))
    return result


class PanelView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        texts = bot.texts
        self.toggle_auth.label = texts.get("panel.button_authorized")
        self.toggle_unauth.label = texts.get("panel.button_unauthorized")
        self.toggle_spam.label = texts.get("panel.button_spam")
        config = bot.settings.get(guild_id)
        self.spam_profile.placeholder = texts.get("panel.select_spam_profile")
        self.spam_profile.options = [
            discord.SelectOption(
                label=texts.get("panel.spam_profile_option", level=level, action=action["label"]),
                value=f"{level}|{action['value']}",
                default=level == config["strictness"] and action["value"] == config["spam_action"],
            )
            for level in texts.get("panel.levels")
            for action in texts.get("panel.actions.spam")
        ]
        self.unauthorized_action.placeholder = texts.get("panel.select_unauthorized_action")
        self.unauthorized_action.options = [
            discord.SelectOption(
                label=item["label"], value=item["value"], default=item["value"] == config["unauthorized_action"]
            )
            for item in texts.get("panel.actions.unauthorized")
        ]
        self.authorized_action.placeholder = texts.get("panel.select_authorized_action")
        self.authorized_action.options = [
            discord.SelectOption(
                label=item["label"], value=item["value"], default=item["value"] == config["authorized_action"]
            )
            for item in texts.get("panel.actions.authorized")
        ]
        self.log_channel.placeholder = texts.get("panel.select_log_channel")
        self.whitelist_button.label = texts.get("panel.button_whitelist")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        texts = self.bot.texts
        if not owner_only(interaction):
            await interaction.response.send_message(
                embed=make_embed(
                    texts.get("panel.permission_title"),
                    texts.get("panel.permission_component"),
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
            return False
        if interaction.guild_id != self.guild_id:
            await interaction.response.send_message(
                embed=make_embed(
                    texts.get("panel.stale_title"), texts.get("panel.stale_description"), discord.Color.red()
                ),
                ephemeral=True,
            )
            return False
        return True

    async def refresh(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(embed=panel_embed(self.bot, interaction.guild), view=self)

    @discord.ui.button(label=_TEXT.get("panel.button_authorized"), style=discord.ButtonStyle.secondary)
    async def toggle_auth(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        config = self.bot.settings.get(self.guild_id)
        config["authorized"] = not config["authorized"]
        self.bot.settings.save()
        await self.refresh(interaction)

    @discord.ui.button(label=_TEXT.get("panel.button_unauthorized"), style=discord.ButtonStyle.secondary)
    async def toggle_unauth(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        config = self.bot.settings.get(self.guild_id)
        config["unauthorized"] = not config["unauthorized"]
        self.bot.settings.save()
        await self.refresh(interaction)

    @discord.ui.button(label=_TEXT.get("panel.button_spam"), style=discord.ButtonStyle.secondary)
    async def toggle_spam(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        config = self.bot.settings.get(self.guild_id)
        config["spam"] = not config["spam"]
        self.bot.settings.save()
        await self.refresh(interaction)

    @discord.ui.select(
        placeholder=_TEXT.get("panel.select_spam_profile"),
        options=[discord.SelectOption(label="Medium · 禁言 10 分鐘", value="Medium|timeout")],
    )
    async def spam_profile(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        level, action = select.values[0].split("|", 1)
        config = self.bot.settings.get(self.guild_id)
        config["strictness"] = level
        config["spam_action"] = action
        self.bot.settings.save()
        await self.refresh(interaction)

    @discord.ui.select(
        placeholder=_TEXT.get("panel.select_unauthorized_action"),
        options=[discord.SelectOption(label="踢出觸發者", value="kick_invoker")],
    )
    async def unauthorized_action(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.bot.settings.get(self.guild_id)["unauthorized_action"] = select.values[0]
        self.bot.settings.save()
        await self.refresh(interaction)

    @discord.ui.select(
        placeholder=_TEXT.get("panel.select_authorized_action"),
        options=[discord.SelectOption(label="封鎖 Bot 與邀請者", value="ban_pair")],
    )
    async def authorized_action(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.bot.settings.get(self.guild_id)["authorized_action"] = select.values[0]
        self.bot.settings.save()
        await self.refresh(interaction)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder=_TEXT.get("panel.select_log_channel"),
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        min_values=0,
        max_values=1,
    )
    async def log_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        values = interaction.data.get("values", [])
        channel_id = int(values[0]) if values else None
        if channel_id is not None:
            channel = interaction.guild.get_channel(channel_id)
            permissions = channel.permissions_for(interaction.guild.me) if channel else None
            if not permissions or not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
                await interaction.response.send_message(
                    embed=make_embed(
                        self.bot.texts.get("panel.permission_title"),
                        self.bot.texts.get("panel.log_channel_unavailable"),
                        discord.Color.red(),
                    ),
                    ephemeral=True,
                )
                return
        self.bot.settings.get(self.guild_id)["log_channel_id"] = channel_id
        self.bot.settings.save()
        await self.refresh(interaction)

    @discord.ui.button(label=_TEXT.get("panel.button_whitelist"), style=discord.ButtonStyle.secondary)
    async def whitelist_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        config = self.bot.settings.get(self.guild_id)
        modal = WhitelistModal(self.bot, self.guild_id, config.get("whitelist_ids", []))
        await interaction.response.send_modal(modal)


class WhitelistModal(discord.ui.Modal):
    def __init__(self, bot: commands.Bot, guild_id: int, whitelist_ids: list[int]) -> None:
        self.bot = bot
        self.guild_id = guild_id
        super().__init__(title=bot.texts.get("panel.whitelist_modal_title"))
        self.ids_input = discord.ui.TextInput(
            label=bot.texts.get("panel.whitelist_modal_label"),
            placeholder=bot.texts.get("panel.whitelist_modal_placeholder"),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=4000,
            default="\n".join(str(value) for value in whitelist_ids),
        )
        self.add_item(self.ids_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not owner_only(interaction) or interaction.guild_id != self.guild_id:
            return await interaction.response.send_message(
                embed=make_embed(
                    self.bot.texts.get("panel.permission_title"),
                    self.bot.texts.get("panel.permission_component"),
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
        raw_ids = self.ids_input.value.replace(",", "\n").split()
        if len(raw_ids) > 100 or any(not value.isdecimal() or not 0 < int(value) < 2**64 for value in raw_ids):
            return await interaction.response.send_message(
                embed=make_embed(
                    self.bot.texts.get("panel.whitelist_invalid_title"),
                    self.bot.texts.get("panel.whitelist_invalid"),
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
        self.bot.settings.get(self.guild_id)["whitelist_ids"] = sorted({int(value) for value in raw_ids})
        self.bot.settings.save()
        await interaction.response.edit_message(
            embed=panel_embed(self.bot, interaction.guild),
            view=PanelView(self.bot, self.guild_id),
        )


class PanelCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name=_TEXT.get("panel.command_name"), description=_TEXT.get("panel.command_description")
    )
    async def panel(self, interaction: discord.Interaction) -> None:
        texts = self.bot.texts
        if not owner_only(interaction):
            return await interaction.response.send_message(
                embed=make_embed(
                    texts.get("panel.permission_title"),
                    texts.get("panel.permission_owner"),
                    discord.Color.red(),
                ),
                ephemeral=True,
            )
        await interaction.response.send_message(
            embed=panel_embed(self.bot, interaction.guild),
            view=PanelView(self.bot, interaction.guild_id),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PanelCog(bot))
