from __future__ import annotations

import logging

import discord

from core.ui import make_embed

log = logging.getLogger("anti_raid.notifications")


async def send_alert(bot, guild: discord.Guild, text: str) -> None:
    config = bot.settings.get(guild.id)
    candidates = (
        guild.get_channel(config.get("log_channel_id")) if config.get("log_channel_id") else None,
        guild.get_channel(config.get("setup_channel_id")) if config.get("setup_channel_id") else None,
        discord.utils.get(guild.text_channels, name=bot.texts.get("setup.log_channel_name")),
        discord.utils.get(guild.text_channels, name=bot.texts.get("setup.channel_name")),
    )
    for channel in dict.fromkeys(item for item in candidates if item is not None):
        try:
            await channel.send(embed=make_embed(bot.texts.get("defense.alert_title"), text, discord.Color.orange()))
            return
        except discord.HTTPException:
            continue
    try:
        owner = guild.owner or await guild.fetch_member(guild.owner_id)
        await owner.send(embed=make_embed(bot.texts.get("defense.alert_title"), text, discord.Color.orange()))
    except (discord.Forbidden, discord.HTTPException):
        log.warning("Could not deliver defense report in guild %s", guild.id)
