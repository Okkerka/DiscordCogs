"""Tracked Components V2 paginator for TIDAL user playlists."""

from __future__ import annotations

import asyncio
from typing import Sequence

import discord

from .display import clamp_text, escape_display
from .interactions import safe_defer


class PlaylistMenuView(discord.ui.LayoutView):
    """Short-lived, tracked Components V2 playlist paginator (replaces SimpleMenu)."""

    def __init__(self, pages: Sequence[discord.Embed], *, author_id: int | None = None, timeout: float = 120.0) -> None:
        super().__init__(timeout=timeout)
        self.pages = list(pages)
        self.author_id = author_id
        self.page = 0
        self.message: discord.Message | None = None
        self._lock = asyncio.Lock()
        self._build_layout()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id is not None and getattr(getattr(interaction, "user", None), "id", None) != self.author_id:
            return False
        return True

    def _build_layout(self) -> None:
        self.clear_items()
        embed = self.pages[self.page] if self.pages else None
        title = escape_display(getattr(embed, "title", "") or "Your Tidal Playlists", 200)
        desc = getattr(embed, "description", "") or "No playlists found."
        text = clamp_text(
            f"## {title}\nPage {self.page + 1}/{max(1, len(self.pages))}\n\n{desc}",
            4_000,
        )
        container = discord.ui.Container(accent_colour=discord.Colour.teal())
        container.add_item(discord.ui.TextDisplay(text))
        if len(self.pages) > 1:
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            back = discord.ui.Button(
                label="Back",
                style=discord.ButtonStyle.secondary,
                disabled=self.page <= 0,
            )
            back.callback = self._back
            nxt = discord.ui.Button(
                label="Next",
                style=discord.ButtonStyle.secondary,
                disabled=self.page >= len(self.pages) - 1,
            )
            nxt.callback = self._next
            container.add_item(discord.ui.ActionRow(back, nxt))
        self.add_item(container)

    async def _turn(self, interaction: discord.Interaction, delta: int) -> None:
        if not await safe_defer(interaction):
            return
        async with self._lock:
            if self.is_finished():
                return
            prev_page = self.page
            self.page = max(0, min(len(self.pages) - 1, self.page + delta))
            self._build_layout()
            try:
                await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())
            except (discord.NotFound, discord.Forbidden):
                self.message = None
                self.stop()
            except discord.HTTPException:
                self.page = prev_page
                self._build_layout()

    async def _back(self, interaction: discord.Interaction) -> None:
        await self._turn(interaction, -1)

    async def _next(self, interaction: discord.Interaction) -> None:
        await self._turn(interaction, 1)

    async def on_timeout(self) -> None:
        async with self._lock:
            for child in self.walk_children():
                if isinstance(child, discord.ui.Button):
                    child.disabled = True
            message = self.message
            self.message = None
            if message is not None:
                try:
                    await message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
            self.stop()
