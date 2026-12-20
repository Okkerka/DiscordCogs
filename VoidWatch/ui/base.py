"""Shared Components V2 helpers and server-only guarded base LayoutView."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import ui

from ..services.notifier import check_setup_context

if TYPE_CHECKING:
    from ..commands.cog import VoidWatch

log = logging.getLogger("red.voidwatch.ui")

MAX_COMPONENTS_TEXT_CHARS = 3800  # Leave safety margin under Discord's 4,000-char limit
DEFAULT_ACCENT = 0x8F5CFF
ALERT_WARN_ACCENT = 0xE67E22


def _truncate_text(text: str, limit: int = MAX_COMPONENTS_TEXT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def _count_components(view: ui.LayoutView) -> int:
    return sum(1 for _ in view.walk_children())


def _total_text_chars(view: ui.LayoutView) -> int:
    total = 0
    for item in view.walk_children():
        if isinstance(item, ui.TextDisplay):
            total += len(item.content)
    return total


def _make_button(
    label: str,
    callback,
    *,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    disabled: bool = False,
) -> ui.Button:
    btn = ui.Button(label=label, style=style, disabled=disabled)
    btn.callback = callback
    return btn


class _GuardedPanelView(ui.LayoutView):
    """Server-only panel verifying author, guild, allowed server/role/channel, and liveness."""

    def __init__(self, cog: VoidWatch, author_id: int, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.author_id = author_id
        self.guild_id = guild_id
        self.message: discord.Message | None = None
        self._edit_lock = asyncio.Lock()
        cog._views.add(self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            self.is_finished()
            or self.cog._closed
            or interaction.guild_id != self.guild_id
            or interaction.user.id != self.author_id
        ):
            await interaction.response.send_message(
                "This panel belongs to another user or has expired. Run `/voidwatch settings` again.",
                ephemeral=True,
            )
            return False

        allowed_guilds = await self.cog.get_allowed_guilds()
        reason = check_setup_context(
            interaction.guild,
            interaction.channel_id,
            interaction.user,
            allowed_guilds,
        )
        if reason is not None:
            await interaction.response.send_message(reason, ephemeral=True)
            return False
        return True

    def stop(self) -> None:
        self.cog._views.discard(self)
        super().stop()

    async def on_timeout(self) -> None:
        self.cog._views.discard(self)
        for item in self.walk_children():
            if isinstance(item, (ui.Button, ui.Select)):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: ui.Item[Any],
    ) -> None:
        log.error("VoidWatch UI error (%s).", type(error).__name__)
        send = (
            interaction.followup.send
            if interaction.response.is_done()
            else interaction.response.send_message
        )
        try:
            await send(
                "Could not complete that action. Re-open `/voidwatch settings` and try again.",
                ephemeral=True,
            )
        except discord.HTTPException:
            pass
