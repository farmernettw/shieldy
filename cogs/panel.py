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
    active = config["enabled"] and any(config[k] for k in ("authorized", "unauthorized", "spam"))
    if not config["enabled"]:
        setup = guild.get_channel(config["setup_channel_id"]) if config.get("setup_channel_id") else None
        status = texts.get("panel.pending", channel=setup.mention if setup else "#security-owner")
    else:
        status = texts.get("panel.live" if active else "panel.paused")
    result = make_embed(texts.get("panel.title"), status,
                        discord.Color.green() if active else discord.Color.orange())
    for module in ("authorized", "unauthorized", "spam"):
        value = config[f"{module}_action"]
        label = next((item["label"] for item in texts.get(f"panel.actions.{module}")
                      if item["value"] == value), texts.get("panel.invalid_action"))
        if module == "spam":
            label = f"{config['strictness']} · {label}"
        badge = texts.get("panel.enabled" if config[module] else "panel.disabled")
        result.add_field(name=texts.get(f"panel.field_{module}"), value=f"**{badge}**\n{label}")
    enforcing = config["authorized"] and config["authorized_action"] in ("kick_bot", "ban_bot", "ban_pair")
    invite_status = "invite_off" if not config["authorized"] else (
        "invite_kick" if enforcing and config["kick_risky_bots"] else "invite_warn"
    )
    result.add_field(name=texts.get("panel.invite_title"), value=texts.get(f"panel.{invite_status}"), inline=False)
    channel_id = config.get("log_channel_id") or config.get("setup_channel_id")
    channel = guild.get_channel(channel_id) if channel_id else None
    result.add_field(name=texts.get("panel.field_log_channel"),
                     value=channel.mention if channel else texts.get("panel.log_missing"), inline=False)
    if guild.me:
        required = set()
        if enforcing and config["kick_risky_bots"]:
            required.add("kick_members")
        if config["authorized"]:
            required.add("view_audit_log")
            if config["authorized_action"] in ("kick_bot", "ban_bot", "ban_pair"):
                required.update(("manage_channels", "manage_roles", "manage_webhooks",
                                 "manage_messages", "read_message_history", "manage_guild"))
        for module, actions in (
            ("authorized", {"kick_bot": "kick_members", "ban_bot": "ban_members", "ban_pair": "ban_members"}),
            ("unauthorized", {"kick_invoker": "kick_members", "ban_invoker": "ban_members", "ban_app": "ban_members"}),
            ("spam", {"kick": "kick_members", "ban": "ban_members", "timeout": "moderate_members"}),
        ):
            if config[module] and (permission := actions.get(config[f"{module}_action"])):
                required.add(permission)
        if config["spam"] or (config["unauthorized"] and config["unauthorized_action"] != "alert"):
            required.add("manage_messages")
        if config["spam"]:
            required.add("manage_webhooks")
        missing = [key for key in sorted(required) if not getattr(guild.me.guild_permissions, key)]
        if channel:
            permissions = channel.permissions_for(guild.me)
            missing.extend(key for key in ("view_channel", "send_messages", "embed_links")
                           if not getattr(permissions, key))
        if missing:
            result.color = discord.Color.orange()
            result.add_field(name=texts.get("panel.missing_permissions"),
                             value="、".join(key.replace("_", " ").title() for key in missing), inline=False)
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


async def save_panel(bot, guild_id, interaction, **changes):
    try:
        bot.settings.update(guild_id, **changes)
    except OSError:
        await interaction.response.send_message(
            embed=make_embed(bot.texts.get("panel.save_failed"), color=discord.Color.red()), ephemeral=True
        )
        return
    await interaction.response.edit_message(
        embed=panel_embed(bot, interaction.guild), view=PanelView(bot, guild_id)
    )


class PanelView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        texts = bot.texts
        config = bot.settings.get(guild_id)
        for button, module in ((self.toggle_auth, "authorized"), (self.toggle_unauth, "unauthorized"),
                               (self.toggle_spam, "spam")):
            button.label = texts.get("panel.turn_off" if config[module] else "panel.turn_on",
                                     module=texts.get(f"panel.field_{module}"))
            button.style = discord.ButtonStyle.secondary if config[module] else discord.ButtonStyle.primary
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
                label=f'外部 App · {item["label"]}', value=item["value"], default=item["value"] == config["unauthorized_action"]
            )
            for item in texts.get("panel.actions.unauthorized")
        ]
        self.authorized_action.placeholder = texts.get("panel.select_authorized_action")
        self.authorized_action.options = [
            discord.SelectOption(
                label=f'Bot Raid · {item["label"]}', value=item["value"], default=item["value"] == config["authorized_action"]
            )
            for item in texts.get("panel.actions.authorized")
        ]
        self.log_channel.placeholder = texts.get("panel.select_log_channel")
        if config.get("log_channel_id"):
            self.log_channel.default_values = [discord.Object(id=config["log_channel_id"], type=discord.TextChannel)]
        self.invite_guard.label = texts.get("panel.invite_disable" if config["kick_risky_bots"] else "panel.invite_enable")
        self.invite_guard.disabled = not config["authorized"] or config["authorized_action"] == "alert"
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

    @discord.ui.button(label=_TEXT.get("panel.button_authorized"), style=discord.ButtonStyle.secondary)
    async def toggle_auth(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        config = self.bot.settings.get(self.guild_id)
        await save_panel(self.bot, self.guild_id, interaction, authorized=not config["authorized"])

    @discord.ui.button(label=_TEXT.get("panel.button_unauthorized"), style=discord.ButtonStyle.secondary)
    async def toggle_unauth(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        config = self.bot.settings.get(self.guild_id)
        await save_panel(self.bot, self.guild_id, interaction, unauthorized=not config["unauthorized"])

    @discord.ui.button(label=_TEXT.get("panel.button_spam"), style=discord.ButtonStyle.secondary)
    async def toggle_spam(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        config = self.bot.settings.get(self.guild_id)
        await save_panel(self.bot, self.guild_id, interaction, spam=not config["spam"])

    @discord.ui.select(
        placeholder=_TEXT.get("panel.select_spam_profile"),
        options=[discord.SelectOption(label="Medium · 禁言 10 分鐘", value="Medium|timeout")],
    )
    async def spam_profile(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        level, action = select.values[0].split("|", 1)
        await save_panel(self.bot, self.guild_id, interaction, strictness=level, spam_action=action)

    @discord.ui.select(
        placeholder=_TEXT.get("panel.select_unauthorized_action"),
        options=[discord.SelectOption(label="踢出觸發者", value="kick_invoker")],
    )
    async def unauthorized_action(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        await save_panel(self.bot, self.guild_id, interaction, unauthorized_action=select.values[0])

    @discord.ui.select(
        placeholder=_TEXT.get("panel.select_authorized_action"),
        options=[discord.SelectOption(label="封鎖 Bot 與邀請者", value="ban_pair")],
    )
    async def authorized_action(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        await save_panel(self.bot, self.guild_id, interaction, authorized_action=select.values[0])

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
        await save_panel(self.bot, self.guild_id, interaction, log_channel_id=channel_id)

    @discord.ui.button(label=_TEXT.get("panel.invite_enable"), style=discord.ButtonStyle.secondary)
    async def invite_guard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        config = self.bot.settings.get(self.guild_id)
        await save_panel(self.bot, self.guild_id, interaction, kick_risky_bots=not config["kick_risky_bots"])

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
        await save_panel(self.bot, self.guild_id, interaction, whitelist_ids=sorted(set(map(int, raw_ids))))


class PanelCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name=_TEXT.get("panel.command_name"), description=_TEXT.get("panel.command_description")
    )
    @app_commands.guild_only()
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
