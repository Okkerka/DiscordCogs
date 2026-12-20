"""Cache-backed Components V2 browser for active fissures and Arbitrations (0 API calls)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import discord
from discord import ui

from .base import DEFAULT_ACCENT, MAX_COMPONENTS_TEXT_CHARS, _GuardedPanelView, _make_button, _truncate_text

if TYPE_CHECKING:
    from ..commands.cog import VoidWatch


class ActiveFissuresView(_GuardedPanelView):
    """Browse currently active fissures and Arbitrations from the poller's RAM cache."""

    def __init__(
        self,
        cog: VoidWatch,
        author_id: int,
        guild_id: int,
        *,
        initial_filter: str = "matching",
        from_dashboard: bool = False,
        back_tab: str = "fissures",
    ) -> None:
        super().__init__(cog, author_id, guild_id)
        self.filter_mode = initial_filter
        self.from_dashboard = from_dashboard
        self.back_tab = back_tab
        self.rebuild()

    def _arbi_lines(self) -> tuple[str, list[str]]:
        now = time.time()
        cur = self.cog.extras_poller.current_arbi
        upcoming = [a for a in self.cog.extras_poller.upcoming_arbis if a.tier in ("S", "A") and a.expiry_ts > now]
        lines: list[str] = []
        if cur is not None and cur.expiry_ts > now:
            lines.append(
                f"**Current:** `[{cur.tier}-Tier]` **{cur.location_display}** — {cur.mission_type} ({cur.faction})\n"
                f"Est. Yield: **{cur.ve_min_low:.1f}–{cur.ve_min_high:.1f} VE/min** ({cur.ve_hr_min}–{cur.ve_hr_max} VE/hr) "
                f"• Difficulty: `{cur.difficulty}` • Ends <t:{cur.expiry_ts}:R>"
            )
            if cur.note:
                lines.append(f"-# Tip: {cur.note}")
        else:
            lines.append("No live Arbitration cached yet. Ask the owner to run `[p]vwset poll` or subscribe to Arbitrations.")

        if upcoming:
            lines.append("\n**Upcoming S/A-Tier Arbitrations:**")
            for a in upcoming[:8]:
                lines.append(
                    f"- `[{a.tier}]` **{a.location_display}** ({a.mission_type}) — "
                    f"**{a.ve_min_low:.1f}–{a.ve_min_high:.1f} VE/min** • Starts <t:{a.activation_ts}:R>"
                )
        return "Arbitrations (arbi.guide / browse.wf)", lines

    def _filtered_lines(self) -> tuple[str, list[str]]:
        if self.filter_mode == "arbitration":
            return self._arbi_lines()

        active = self.cog.poller.get_active_fissures()
        if self.filter_mode == "matching":
            matches = self.cog.matcher.match_for_user(self.author_id, active, ignore_time=True)
            title = f"Active Fissures — Matching Mine ({len(matches)})"
            lines = [
                f"**{m.fissure.mode_short} {m.fissure.tier} {m.fissure.mission_type}** — "
                f"{m.fissure.location_display} • <t:{m.fissure.expiry_ts}:R> *(rules: {', '.join(m.rule_names)})*"
                for m in matches
            ]
            return title, lines

        if self.filter_mode == "steel_path":
            subset = [f for f in active if f.mode == "steel_path"]
            title = f"Active Fissures — Steel Path ({len(subset)})"
        elif self.filter_mode == "omnia":
            subset = [f for f in active if f.tier == "Omnia"]
            title = f"Active Fissures — Omnia ({len(subset)})"
        elif self.filter_mode == "void_storm":
            subset = [f for f in active if f.mode == "void_storm"]
            title = f"Active Fissures — Void Storms ({len(subset)})"
        else:
            subset = active
            title = f"Active Fissures — All ({len(subset)})"

        lines = [
            f"**{f.mode_short} {f.tier} {f.mission_type}** — {f.location_display} • <t:{f.expiry_ts}:R>"
            for f in subset
        ]
        return title, lines

    def rebuild(self) -> None:
        self.clear_items()
        title, lines = self._filtered_lines()
        if not lines:
            if self.cog.poller.stats.last_poll_ts == 0:
                body = "No fissure data cached yet. Add a rule or ask the owner to run `[p]vwset poll`."
            elif self.filter_mode == "matching":
                body = "No active fissures currently match your enabled rules."
            else:
                body = "No active fissures in this category right now."
        else:
            body_lines: list[str] = []
            used = 0
            omitted = 0
            for line in lines:
                cost = len(line) + 1
                if body_lines and used + cost > MAX_COMPONENTS_TEXT_CHARS - 200:
                    omitted += 1
                    continue
                body_lines.append(line)
                used += cost
            if omitted:
                body_lines.append(f"-# …and {omitted} more entry(s).")
            body = "\n".join(body_lines)

        stats = self.cog.poller.stats
        source_label = self.cog.extras_poller.stats.last_arbi_source if self.filter_mode == "arbitration" else stats.last_source
        footer = (
            f"-# Served from RAM cache (0 API calls) • Source: `{source_label}`"
            + (f" • Updated <t:{int(stats.last_poll_ts)}:R>" if stats.last_poll_ts and self.filter_mode != "arbitration" else "")
        )

        container = ui.Container(accent_colour=DEFAULT_ACCENT)
        container.add_item(ui.TextDisplay(_truncate_text(f"### {title}")))
        container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        container.add_item(ui.TextDisplay(_truncate_text(body)))
        container.add_item(ui.TextDisplay(footer))

        async def _switch(mode: str, interaction: discord.Interaction) -> None:
            self.filter_mode = mode
            self.rebuild()
            await interaction.response.edit_message(view=self)

        container.add_item(
            ui.ActionRow(
                _make_button(
                    "Mine",
                    lambda i: _switch("matching", i),
                    style=discord.ButtonStyle.primary if self.filter_mode == "matching" else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    "All",
                    lambda i: _switch("all", i),
                    style=discord.ButtonStyle.primary if self.filter_mode == "all" else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    "Steel Path",
                    lambda i: _switch("steel_path", i),
                    style=discord.ButtonStyle.primary if self.filter_mode == "steel_path" else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    "Omnia",
                    lambda i: _switch("omnia", i),
                    style=discord.ButtonStyle.primary if self.filter_mode == "omnia" else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    "Void Storms",
                    lambda i: _switch("void_storm", i),
                    style=discord.ButtonStyle.primary if self.filter_mode == "void_storm" else discord.ButtonStyle.secondary,
                ),
            )
        )

        row2: list[ui.Item[Any]] = [
            _make_button(
                "Arbitration",
                lambda i: _switch("arbitration", i),
                style=discord.ButtonStyle.primary if self.filter_mode == "arbitration" else discord.ButtonStyle.secondary,
            )
        ]
        if self.from_dashboard:
            async def _back(interaction: discord.Interaction) -> None:
                from .dashboard import FissureDashboardView

                settings = await self.cog.get_or_create_user(interaction.user.id)
                self.stop()
                dashboard = FissureDashboardView(
                    self.cog,
                    self.author_id,
                    self.guild_id,
                    settings=settings,
                    initial_tab=self.back_tab,
                )
                dashboard.message = interaction.message
                await interaction.response.edit_message(view=dashboard)

            row2.append(_make_button("Back to Dashboard", _back, style=discord.ButtonStyle.secondary))

        container.add_item(ui.ActionRow(*row2))
        self.add_item(container)
