from __future__ import annotations

import discord


def owner_only(interaction: discord.Interaction) -> bool:
    return bool(interaction.guild and interaction.user.id == interaction.guild.owner_id)


def make_embed(title: str, description: str = "", color: discord.Color | None = None) -> discord.Embed:
    return discord.Embed(
        title=title,
        description=description,
        color=color or discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )


class OwnerConfirmation(discord.ui.View):
    """One-use confirmation for a deferred, private interaction."""

    def __init__(self, guild_id: int):
        super().__init__(timeout=60)
        self.guild_id = guild_id
        self.confirmed = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return owner_only(interaction) and interaction.guild_id == self.guild_id and not self.is_finished()

    @discord.ui.button(label="確認執行", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        self.confirmed = True
        self.stop()
        await interaction.response.edit_message(content="已確認操作。請查看後續結果。", view=None)

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.stop()
        await interaction.response.edit_message(content="已取消，未進行變更。", view=None)


async def confirm_operation(interaction: discord.Interaction, prompt: str) -> bool:
    view = OwnerConfirmation(interaction.guild_id)
    message = await interaction.followup.send(prompt, view=view, ephemeral=True, wait=True)
    if await view.wait():
        await message.edit(content="確認已逾時，未進行變更。", view=None)
    return view.confirmed
