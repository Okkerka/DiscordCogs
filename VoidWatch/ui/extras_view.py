"""Components V2 views for non-fissure World Alerts and Missed-While-Quiet recap."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import discord
from discord import ui

from ..core.arbi_data import (
    ARBI_TIERS,
    CAMBION_STATES,
    DUVIRI_STATES,
    INVASION_REWARD_LABELS,
    INVASION_REWARD_OPTIONS,
    VALLIS_STATES,
)
from ..core.models import (
    ArbitrationPrefs,
    BaroPrefs,
    CyclePrefs,
    InvasionPrefs,
    UserSettings,
)
from .base import DEFAULT_ACCENT, MAX_COMPONENTS_TEXT_CHARS, _GuardedPanelView, _make_button, _truncate_text
from .modals import ArbitrationFilterModal, CycleSettingsModal

if TYPE_CHECKING:
    from ..commands.cog import VoidWatch


class ExtrasSettingsView(_GuardedPanelView):
    """Configure DM alerts for Arbitrations, Rare Invasions, Baro Ki'Teer, and Cycles."""

    def __init__(
        self,
        cog: VoidWatch,
        author_id: int,
        guild_id: int,
        *,
        settings: UserSettings,
    ) -> None:
        super().__init__(cog, author_id, guild_id)
        self.settings = settings
        self.rebuild()

    async def refresh(self, interaction: discord.Interaction) -> None:
        self.settings = await self.cog.get_or_create_user(self.author_id)
        self.rebuild()
        await interaction.response.edit_message(view=self)

    def _summary_text(self) -> str:
        ex = self.settings.extras
        arbi = ex.arbitration
        inv = ex.invasions
        baro = ex.baro
        cy = ex.cycles

        arbi_tiers = "/".join(arbi.tiers) if arbi.tiers else "Any"
        arbi_ve = f">= {arbi.min_ve_per_min:.1f} VE/min" if arbi.min_ve_per_min > 0 else "any yield"
        inv_list = ", ".join(INVASION_REWARD_LABELS.get(r, r) for r in inv.rewards) if inv.rewards else "none"
        cy_parts: list[str] = []
        if cy.cetus_night:
            cy_parts.append(f"Plains Night (-{cy.cetus_night_lead_minutes}m)")
        if cy.cetus_day:
            cy_parts.append("Plains Day")
        if cy.cambion_states:
            cy_parts.append(f"Cambion: {'/'.join(cy.cambion_states)}")
        if cy.vallis_states:
            cy_parts.append(f"Vallis: {'/'.join(cy.vallis_states)}")
        if cy.duviri_states:
            cy_parts.append(f"Duviri: {'/'.join(cy.duviri_states)}")
        cy_txt = "; ".join(cy_parts) if cy_parts else "none"

        live_arbi = self.cog.extras_poller.current_arbi
        if live_arbi is not None and live_arbi.expiry_ts > time.time():
            live_line = (
                f"-# Live Arbi: **[{live_arbi.tier}] {live_arbi.location_display}** "
                f"({live_arbi.mission_type}) • {live_arbi.ve_min_low:.1f}–{live_arbi.ve_min_high:.1f} VE/min "
                f"• <t:{live_arbi.expiry_ts}:R>"
            )
        else:
            live_line = "-# Live Arbi: not cached yet (refreshes automatically when subscribed)."

        return (
            f"**Arbitrations:** `{'ON' if arbi.enabled else 'OFF'}` — Tiers `{arbi_tiers}` • {arbi_ve}\n"
            f"{live_line}\n"
            f"**Rare Invasions:** `{'ON' if inv.enabled else 'OFF'}` — {inv_list}\n"
            f"**Baro Ki'Teer:** `{'ON' if baro.enabled else 'OFF'}` — arrival + `{baro.before_departure_hours}h` before exit\n"
            f"**World Cycles:** `{'ON' if cy.enabled else 'OFF'}` — {cy_txt}"
        )

    def rebuild(self) -> None:
        self.clear_items()
        ex = self.settings.extras
        container = ui.Container(accent_colour=DEFAULT_ACCENT)
        container.add_item(ui.TextDisplay("### Warframe World Alerts (DM-Only)"))
        container.add_item(ui.TextDisplay(_truncate_text(self._summary_text(), limit=1800)))
        container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        # Row 1: Module toggles (5 buttons)
        async def _toggle_arbi(i: discord.Interaction) -> None:
            cur = self.settings.extras.arbitration
            await self.cog.update_user_extras(
                self.author_id,
                arbitration=ArbitrationPrefs(not cur.enabled, cur.tiers, cur.min_ve_per_min, cur.missions),
            )
            await self.refresh(i)

        async def _toggle_inv(i: discord.Interaction) -> None:
            cur = self.settings.extras.invasions
            await self.cog.update_user_extras(
                self.author_id,
                invasions=InvasionPrefs(not cur.enabled, cur.rewards),
            )
            await self.refresh(i)

        async def _toggle_baro(i: discord.Interaction) -> None:
            cur = self.settings.extras.baro
            await self.cog.update_user_extras(
                self.author_id,
                baro=BaroPrefs(not cur.enabled, cur.before_departure_hours),
            )
            await self.refresh(i)

        async def _toggle_cycles(i: discord.Interaction) -> None:
            cur = self.settings.extras.cycles
            await self.cog.update_user_extras(
                self.author_id,
                cycles=CyclePrefs(
                    enabled=not cur.enabled,
                    cetus_night_lead_minutes=cur.cetus_night_lead_minutes,
                    cetus_night=cur.cetus_night,
                    cetus_day=cur.cetus_day,
                    cambion_states=cur.cambion_states,
                    vallis_states=cur.vallis_states,
                    duviri_states=cur.duviri_states,
                ),
            )
            await self.refresh(i)

        async def _toggle_cetus(i: discord.Interaction) -> None:
            cur = self.settings.extras.cycles
            new_night = not cur.cetus_night
            new_enabled = new_night or cur.cetus_day or bool(cur.cambion_states or cur.vallis_states or cur.duviri_states)
            await self.cog.update_user_extras(
                self.author_id,
                cycles=CyclePrefs(
                    enabled=new_enabled,
                    cetus_night_lead_minutes=cur.cetus_night_lead_minutes,
                    cetus_night=new_night,
                    cetus_day=cur.cetus_day,
                    cambion_states=cur.cambion_states,
                    vallis_states=cur.vallis_states,
                    duviri_states=cur.duviri_states,
                ),
            )
            await self.refresh(i)

        container.add_item(
            ui.ActionRow(
                _make_button(
                    f"Arbi: {'ON' if ex.arbitration.enabled else 'OFF'}",
                    _toggle_arbi,
                    style=discord.ButtonStyle.success if ex.arbitration.enabled else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    f"Invasions: {'ON' if ex.invasions.enabled else 'OFF'}",
                    _toggle_inv,
                    style=discord.ButtonStyle.success if ex.invasions.enabled else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    f"Baro: {'ON' if ex.baro.enabled else 'OFF'}",
                    _toggle_baro,
                    style=discord.ButtonStyle.success if ex.baro.enabled else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    f"Cycles: {'ON' if ex.cycles.enabled else 'OFF'}",
                    _toggle_cycles,
                    style=discord.ButtonStyle.success if ex.cycles.enabled else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    f"Plains Night: {'ON' if ex.cycles.cetus_night else 'OFF'}",
                    _toggle_cetus,
                    style=discord.ButtonStyle.primary if ex.cycles.cetus_night else discord.ButtonStyle.secondary,
                ),
            )
        )

        # Row 2: Arbitration Tier Select
        arbi_select = ui.Select(
            placeholder="Arbitration Tiers (empty = Any)",
            min_values=0,
            max_values=len(ARBI_TIERS),
            options=[
                discord.SelectOption(
                    label=f"{t}-Tier",
                    value=t,
                    default=t in ex.arbitration.tiers,
                )
                for t in ARBI_TIERS
            ],
        )

        async def _on_arbi_tiers(i: discord.Interaction) -> None:
            cur = self.settings.extras.arbitration
            selected = tuple(arbi_select.values)
            await self.cog.update_user_extras(
                self.author_id,
                arbitration=ArbitrationPrefs(bool(selected), selected, cur.min_ve_per_min, cur.missions),
            )
            await self.refresh(i)

        arbi_select.callback = _on_arbi_tiers
        container.add_item(ui.ActionRow(arbi_select))

        # Row 3: Invasion Rewards Select
        inv_select = ui.Select(
            placeholder="Rare Invasion Rewards",
            min_values=0,
            max_values=len(INVASION_REWARD_OPTIONS),
            options=[
                discord.SelectOption(
                    label=label,
                    value=key,
                    default=key in ex.invasions.rewards,
                )
                for key, label in INVASION_REWARD_OPTIONS
            ],
        )

        async def _on_inv(i: discord.Interaction) -> None:
            selected = tuple(inv_select.values)
            await self.cog.update_user_extras(
                self.author_id,
                invasions=InvasionPrefs(bool(selected), selected),
            )
            await self.refresh(i)

        inv_select.callback = _on_inv
        container.add_item(ui.ActionRow(inv_select))

        # Row 4: Combined Cycle States Select (Plains, Cambion, Vallis, Duviri — 11 options total)
        cycle_options: list[discord.SelectOption] = [
            discord.SelectOption(
                label="Plains of Eidolon: Night",
                value="cetus:night",
                default=(ex.cycles.enabled and ex.cycles.cetus_night),
            ),
            discord.SelectOption(
                label="Plains of Eidolon: Day",
                value="cetus:day",
                default=(ex.cycles.enabled and ex.cycles.cetus_day),
            ),
        ]
        for s in CAMBION_STATES:
            cycle_options.append(
                discord.SelectOption(label=f"Cambion: {s.title()}", value=f"cambion:{s}", default=s in ex.cycles.cambion_states)
            )
        for s in VALLIS_STATES:
            cycle_options.append(
                discord.SelectOption(label=f"Vallis: {s.title()}", value=f"vallis:{s}", default=s in ex.cycles.vallis_states)
            )
        for s in DUVIRI_STATES:
            cycle_options.append(
                discord.SelectOption(label=f"Duviri: {s.title()}", value=f"duviri:{s}", default=s in ex.cycles.duviri_states)
            )

        cycle_select = ui.Select(
            placeholder="Open-World & Duviri Cycle States",
            min_values=0,
            max_values=len(cycle_options),
            options=cycle_options,
        )

        async def _on_cycles(i: discord.Interaction) -> None:
            cetus_night = False
            cetus_day = False
            cambion: list[str] = []
            vallis: list[str] = []
            duviri: list[str] = []
            for val in cycle_select.values:
                world, st = val.split(":", 1)
                if world == "cetus":
                    if st == "night":
                        cetus_night = True
                    elif st == "day":
                        cetus_day = True
                elif world == "cambion":
                    cambion.append(st)
                elif world == "vallis":
                    vallis.append(st)
                elif world == "duviri":
                    duviri.append(st)
            cur = self.settings.extras.cycles
            await self.cog.update_user_extras(
                self.author_id,
                cycles=CyclePrefs(
                    enabled=bool(cetus_night or cetus_day or cambion or vallis or duviri),
                    cetus_night_lead_minutes=cur.cetus_night_lead_minutes,
                    cetus_night=cetus_night,
                    cetus_day=cetus_day,
                    cambion_states=tuple(cambion),
                    vallis_states=tuple(vallis),
                    duviri_states=tuple(duviri),
                ),
            )
            await self.refresh(i)

        cycle_select.callback = _on_cycles
        container.add_item(ui.ActionRow(cycle_select))

        # Row 5: Modals & Back
        async def _open_arbi_modal(i: discord.Interaction) -> None:
            await i.response.send_modal(ArbitrationFilterModal(self, self.settings.extras.arbitration))

        async def _open_cycle_modal(i: discord.Interaction) -> None:
            await i.response.send_modal(CycleSettingsModal(self, self.settings.extras.cycles, self.settings.extras.baro))

        async def _back(i: discord.Interaction) -> None:
            from .dashboard import FissureDashboardView

            settings = await self.cog.get_or_create_user(self.author_id)
            self.stop()
            dash = FissureDashboardView(self.cog, self.author_id, self.guild_id, settings=settings)
            dash.message = i.message
            await i.response.edit_message(view=dash)

        container.add_item(
            ui.ActionRow(
                _make_button("Arbi VE/min & Mission", _open_arbi_modal, style=discord.ButtonStyle.primary),
                _make_button("Plains & Baro Timers", _open_cycle_modal),
                _make_button("Back to Dashboard", _back),
            )
        )
        self.add_item(container)


class MissedRecapView(_GuardedPanelView):
    """Display recent fissure matches suppressed during Quiet Hours or Snooze."""

    def __init__(self, cog: VoidWatch, author_id: int, guild_id: int) -> None:
        super().__init__(cog, author_id, guild_id)
        self.rebuild()

    def rebuild(self) -> None:
        self.clear_items()
        now = time.time()
        missed = self.cog.get_missed_alerts(self.author_id)
        container = ui.Container(accent_colour=DEFAULT_ACCENT)
        container.add_item(ui.TextDisplay(f"### Missed While Quiet / Snoozed ({len(missed)})"))
        container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        if not missed:
            body = "No suppressed fissure matches recorded since the last restart."
        else:
            lines: list[str] = []
            for item in reversed(missed):
                f = item.fissure
                state = f"ACTIVE (<t:{f.expiry_ts}:R>)" if f.expiry_ts > now else "expired"
                why = "quiet hours" if item.reason == "quiet_hours" else "snoozed"
                lines.append(
                    f"**{f.mode_short} {f.tier} {f.mission_type}** — {f.location_display} • "
                    f"`{state}` *(via {', '.join(item.rule_names)}; {why})*"
                )
            body = _truncate_text("\n".join(lines), limit=MAX_COMPONENTS_TEXT_CHARS - 250)

        container.add_item(ui.TextDisplay(body))

        async def _clear(i: discord.Interaction) -> None:
            self.cog.clear_missed_alerts(self.author_id)
            self.rebuild()
            await i.response.edit_message(view=self)

        async def _back(i: discord.Interaction) -> None:
            from .dashboard import FissureDashboardView

            settings = await self.cog.get_or_create_user(self.author_id)
            self.stop()
            dash = FissureDashboardView(
                self.cog,
                self.author_id,
                self.guild_id,
                settings=settings,
                initial_tab="settings",
            )
            dash.message = i.message
            await i.response.edit_message(view=dash)

        container.add_item(
            ui.ActionRow(
                _make_button("Clear Recap", _clear, style=discord.ButtonStyle.danger, disabled=not missed),
                _make_button("Back to Settings", _back),
            )
        )
        self.add_item(container)
