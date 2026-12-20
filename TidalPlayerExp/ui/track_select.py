"""Interactive search track selection view."""

from __future__ import annotations

import asyncio
from typing import Any, List, Optional

import discord

from ..domain.normalization import clamp_text
from .interactions import safe_defer, safe_send_response


class TrackSelectView(discord.ui.View):
    def __init__(self, tracks: List[Any], author: discord.User, timeout: float = 30.0):
        super().__init__(timeout=timeout)
        self.tracks = tracks[:5]
        self.author = author
        self.selected: Optional[Any] = None
        self._event = asyncio.Event()
        self._timed_out = False

        for i, track in enumerate(self.tracks):
            raw_name = getattr(track, "full_name", None) or getattr(track, "name", None)
            name = " ".join(str(raw_name or "").split()) or f"Track {i+1}"
            raw_artist = getattr(getattr(track, "artist", None), "name", "")
            artist = " ".join(str(raw_artist or "").split())
            raw_label = f"{artist} \u2014 {name}" if artist else name
            btn = discord.ui.Button(
                label=clamp_text(raw_label, 80),
                style=discord.ButtonStyle.primary,
                row=0,
            )
            btn.callback = self._make_track_callback(i)
            self.add_item(btn)

        cancel_btn = discord.ui.Button(
            label="Cancel", style=discord.ButtonStyle.danger, row=1
        )
        cancel_btn.callback = self._cancel_callback
        self.add_item(cancel_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await safe_send_response(interaction, "Not your selection.", ephemeral=True)
            return False
        return True

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    def _make_track_callback(self, index: int):
        async def callback(interaction: discord.Interaction) -> None:
            if self._event.is_set():
                await safe_defer(interaction)
                return
            self.selected = self.tracks[index]
            self._disable_all()
            self._event.set()
            self.stop()
            await safe_defer(interaction)

        return callback

    async def _cancel_callback(self, interaction: discord.Interaction) -> None:
        if self._event.is_set():
            await safe_defer(interaction)
            return
        self.selected = None
        self._disable_all()
        self._event.set()
        self.stop()
        await safe_defer(interaction)

    async def wait_for_selection(self) -> Optional[Any]:
        try:
            await asyncio.wait_for(self._event.wait(), timeout=self.timeout)
        except asyncio.TimeoutError:
            if self.selected is None:
                self._timed_out = True
        return self.selected

    async def on_timeout(self) -> None:
        if self.selected is None:
            self._timed_out = True
        self._event.set()
