"""Components V2 now-playing controller for TidalPlayerExp."""
from __future__ import annotations

import math
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import discord

from ..domain.normalization import format_duration
from .display import clamp_text, escape_display, safe_display_url
from .embeds import (
    display_duration,
    display_source,
    source_link_label,
    source_quality_field,
)
from .interactions import safe_defer, safe_followup, safe_send_response

if TYPE_CHECKING:
    from ..domain.models import TrackMeta
    from ..tidalplayer import TidalPlayerExp


def _short(value: str, limit: int = 100) -> str:
    return clamp_text(value, limit)


def _progress_bar(position: float, duration: int, width: int = 16) -> str:
    """Render a compact text progress bar with a knob positioned by elapsed ratio."""
    ratio = max(0.0, min(1.0, position / duration)) if duration > 0 else 0.0
    knob = min(width - 1, round(ratio * (width - 1)))
    return "━" * knob + "●" + "─" * (width - 1 - knob)


def _track_info(
    meta: TrackMeta,
    *,
    autoplay_enabled: bool,
    position: float | None = None,
    paused: bool = False,
    now: float | None = None,
) -> str:
    # These budgets also reserve space for next-up text and controller labels
    # within Discord's 4000-character Components V2 message budget.
    title = escape_display(meta.get("title"), 512) or "Unknown track"
    artist = escape_display(meta.get("artist")) or "Unknown artist"
    album = escape_display(meta.get("album")) or "Unknown album"
    quality_label, quality = source_quality_field(meta)
    duration = display_duration(meta)
    source_url = safe_display_url(meta.get("share_url"))
    autoplay_state = "On" if autoplay_enabled else "Off"
    info = (
        f"## Playing from {escape_display(display_source(meta), 64)}\n"
        f"### {title}\n"
        f"**{artist}**\n"
        f"*{album}*\n\n"
        f"**{quality_label}:** {escape_display(quality)}\n"
        "**Delivery:** Discord Opus\n"
    )
    if meta.get("source") != "Uploaded file":
        info += f"**Autoplay:** {autoplay_state}\n"
    info += f"**Duration:** {duration}"
    if (
        isinstance(position, (int, float))
        and not isinstance(position, bool)
        and math.isfinite(position)
        and position >= 0
    ):
        clock = time.time() if now is None else now
        dur_seconds = meta.get("duration")
        if isinstance(dur_seconds, int) and not isinstance(dur_seconds, bool) and dur_seconds > 0:
            clamped = min(float(dur_seconds), float(position))
            elapsed_s = min(dur_seconds, int(clamped))
            remaining_s = max(0, dur_seconds - elapsed_s)
            elapsed = format_duration(elapsed_s)
            remaining = format_duration(remaining_s)
            bar = _progress_bar(clamped, dur_seconds)
            if paused:
                info += f"\n**Progress:** `{elapsed}` {bar} `{duration}` *(Paused)*"
                info += f"\n**Remaining:** {remaining}"
            else:
                info += f"\n**Progress:** `{elapsed}` {bar} `{duration}`"
                if remaining_s > 0:
                    ends_at = int(round(clock + max(0.0, dur_seconds - clamped)))
                    info += f"\n**Remaining:** {remaining} · Ends <t:{ends_at}:R>"
                else:
                    info += f"\n**Remaining:** {remaining}"
        else:
            elapsed = format_duration(int(position))
            if paused:
                info += f"\n**Progress:** `{elapsed}` *(Paused)*"
            else:
                started_at = int(round(clock - float(position)))
                info += f"\n**Progress:** `{elapsed}` · Started <t:{started_at}:R>"
    if source_url:
        info += f"\n[Open in {escape_display(source_link_label(meta), 64)}]({source_url})"
    return info


class PlayerControllerView(discord.ui.LayoutView):
    """Persistent Components V2 now-playing panel."""

    def __init__(
        self,
        cog: TidalPlayerExp,
        meta: TrackMeta | None = None,
        recommendations: Sequence[Any] = (),
        autoplay_enabled: bool = False,
        paused: bool = False,
        next_up: TrackMeta | None = None,
        position: float | None = None,
        now: float | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.meta = meta or {}
        self.recommendations = list(recommendations)[:25]
        self.autoplay_enabled = autoplay_enabled and self.meta.get("source") != "Uploaded file"
        self.paused = paused
        self.next_up = next_up or {}
        self.position = position
        self._now = now
        self._build_layout()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        is_active = getattr(self.cog, "is_active_controller_message", None)
        if callable(is_active) and not is_active(interaction):
            await safe_send_response(
                interaction,
                "This player panel is outdated. Use the latest panel or run now.",
                ephemeral=True,
            )
            return False
        if await self.cog.can_control_player(interaction):
            return True
        await safe_send_response(
            interaction,
            "Join the bot's voice channel to use playback controls.",
            ephemeral=True,
        )
        return False

    def _build_layout(self) -> None:
        title = str(self.meta.get("title") or "Unknown track")
        image_url = safe_display_url(self.meta.get("image"), 2048)
        autoplay_state = "On" if self.autoplay_enabled else "Off"
        info = _track_info(
            self.meta,
            autoplay_enabled=self.autoplay_enabled,
            position=self.position,
            paused=self.paused,
            now=self._now,
        )
        next_title = escape_display(self.next_up.get("title") or "", 512)
        next_artist = escape_display(self.next_up.get("artist") or "")
        if next_title:
            info += f"\n\n**Next up:** {next_title} — {next_artist or 'Unknown artist'}"

        container = discord.ui.Container(accent_colour=discord.Colour.blue())
        if image_url:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(info),
                    accessory=discord.ui.Thumbnail(
                        media=image_url, description=clamp_text(f"Album art for {title}", 1024)
                    ),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(info))

        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        uploaded = self.meta.get("source") == "Uploaded file"
        if not uploaded:
            container.add_item(discord.ui.TextDisplay("### Suggested songs"))
            container.add_item(discord.ui.ActionRow(self._make_suggestions_select()))
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        autoplay_button = discord.ui.Button(
            label=f"Autoplay: {autoplay_state}",
            style=discord.ButtonStyle.success if self.autoplay_enabled else discord.ButtonStyle.secondary,
            custom_id="tidalplayer:v2:autoplay",
        )
        autoplay_button.callback = self._toggle_autoplay

        pause_button = discord.ui.Button(
            label="Resume" if self.paused else "Pause",
            style=discord.ButtonStyle.primary,
            custom_id="tidalplayer:v2:pause",
        )
        pause_button.callback = self._toggle_pause

        skip_button = discord.ui.Button(
            label="Skip",
            style=discord.ButtonStyle.primary,
            custom_id="tidalplayer:v2:skip",
        )
        skip_button.callback = self._skip

        stop_button = discord.ui.Button(
            label="Stop",
            style=discord.ButtonStyle.danger,
            custom_id="tidalplayer:v2:stop",
        )
        stop_button.callback = self._stop

        buttons = [pause_button, skip_button, stop_button]
        if not uploaded:
            buttons.insert(0, autoplay_button)
        container.add_item(discord.ui.ActionRow(*buttons))
        self.add_item(container)  # attach the populated container to the LayoutView

    def _make_suggestions_select(self) -> discord.ui.Select:
        if not self.recommendations:
            select = discord.ui.Select(
                placeholder="No Track Radio suggestions available",
                options=[discord.SelectOption(label="No suggestions available", value="none")],
                disabled=True,
                custom_id="tidalplayer:v2:suggestions",
            )
        else:
            options = []
            for index, track in enumerate(self.recommendations):
                raw_title = getattr(track, "full_name", None) or getattr(track, "name", None)
                raw_artist = getattr(getattr(track, "artist", None), "name", None)
                title = " ".join(str(raw_title or "").split()) or "Unknown track"
                artist = " ".join(str(raw_artist or "").split())
                options.append(
                    discord.SelectOption(
                        label=_short(title),
                        description=_short(artist) if artist else None,
                        value=str(index),
                    )
                )
            select = discord.ui.Select(
                placeholder="Choose a suggested song",
                options=options,
                custom_id="tidalplayer:v2:suggestions",
            )
        select.callback = self._choose_suggestion
        return select

    async def _toggle_autoplay(self, interaction: discord.Interaction) -> None:
        await self.cog.controller_toggle_autoplay(interaction)

    async def _toggle_pause(self, interaction: discord.Interaction) -> None:
        await self.cog.controller_toggle_pause(interaction)

    async def _stop(self, interaction: discord.Interaction) -> None:
        await self.cog.controller_stop(interaction)

    async def _skip(self, interaction: discord.Interaction) -> None:
        await self.cog.controller_skip(interaction)

    async def _choose_suggestion(self, interaction: discord.Interaction) -> None:
        if not await safe_defer(interaction):
            return
        select = next(
            (
                item for item in self.walk_children()
                if isinstance(item, discord.ui.Select) and item.custom_id == "tidalplayer:v2:suggestions"
            ),
            None,
        )
        if select is None:
            await safe_followup(
                interaction,
                "These suggestions expired. Play a track again to refresh them.",
                ephemeral=True,
            )
            return
        if not select.values or select.values[0] == "none":
            await safe_followup(interaction, "No suggestion was selected.", ephemeral=True)
            return

        try:
            index = int(select.values[0])
        except (TypeError, ValueError):
            index = -1
        if not 0 <= index < len(self.recommendations):
            await safe_followup(
                interaction,
                "These suggestions expired. Play a track again to refresh them.",
                ephemeral=True,
            )
            return

        status = await self.cog.queue_recommendation(interaction, self.recommendations[index])
        if status == "duplicate":
            await safe_followup(interaction, "That suggestion is already in the queue.", ephemeral=True)
        elif status != "queued":
            await safe_followup(interaction, "Could not queue that suggestion.", ephemeral=True)
