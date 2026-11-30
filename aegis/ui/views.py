"""Shared interactive components."""
from __future__ import annotations

import discord


class ConfirmView(discord.ui.View):
    """Two-button confirmation, usable only by the invoking user. ``value`` is True/False/None(timeout)."""

    def __init__(self, user_id: int, *, timeout: float = 45.0, confirm_label: str = "EXECUTE") -> None:
        super().__init__(timeout=timeout)
        self.user_id = user_id
        self.value: bool | None = None
        self.message: discord.Message | None = None
        self.confirm.label = confirm_label

    async def interaction_check(self, itx: discord.Interaction) -> bool:
        if itx.user.id != self.user_id:
            await itx.response.send_message("Not your console.", ephemeral=True)
            return False
        return True

    async def _finish(self, itx: discord.Interaction, value: bool) -> None:
        self.value = value
        for child in self.children:
            child.disabled = True
        await itx.response.edit_message(view=self)
        self.stop()

    @discord.ui.button(label="EXECUTE", style=discord.ButtonStyle.danger)
    async def confirm(self, itx: discord.Interaction, _: discord.ui.Button) -> None:
        await self._finish(itx, True)

    @discord.ui.button(label="ABORT", style=discord.ButtonStyle.secondary)
    async def abort(self, itx: discord.Interaction, _: discord.ui.Button) -> None:
        await self._finish(itx, False)

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass
