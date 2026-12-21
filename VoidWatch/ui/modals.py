"""Modals for rule details, quiet hours, share-code imports, and world alert settings."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import ui

from ..core.models import (
    ArbitrationPrefs,
    BaroPrefs,
    CyclePrefs,
    MAX_LOCATION_LEN,
    MAX_LOCATIONS_PER_RULE,
    MAX_RULE_NAME_LEN,
    QuietHours,
    decode_rules_code,
    parse_hhmm,
    parse_offset_string,
)

if TYPE_CHECKING:
    from .dashboard import FissureDashboardView
    from .extras_view import ExtrasSettingsView
    from .rule_editor import RuleEditorView


class RuleDetailsModal(ui.Modal, title="Rule Details & Filters"):
    name_input = ui.TextInput(
        label="Rule name",
        max_length=MAX_RULE_NAME_LEN,
        placeholder="e.g. SP Omnia Cascade",
    )
    locations_input = ui.TextInput(
        label="Nodes / Planets / Proxima (comma-separated)",
        required=False,
        max_length=250,
        placeholder="e.g. Hepit, Ukko, Veil Proxima (empty = any)",
    )
    min_remaining_input = ui.TextInput(
        label="Min remaining minutes (0–180)",
        required=False,
        max_length=4,
        placeholder="15",
    )
    cooldown_input = ui.TextInput(
        label="Per-rule cooldown minutes (0–1440)",
        required=False,
        max_length=5,
        placeholder="0 (no cooldown)",
    )

    def __init__(self, editor: RuleEditorView) -> None:
        super().__init__(timeout=180)
        self.editor = editor
        self.name_input.default = editor.name
        self.locations_input.default = ", ".join(editor.locations)
        self.min_remaining_input.default = str(editor.min_remaining_minutes)
        self.cooldown_input.default = str(editor.cooldown_minutes)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.editor.interaction_check(interaction):
            return
        name = self.name_input.value.strip()[:MAX_RULE_NAME_LEN] or "Alert Rule"
        locs: list[str] = []
        for part in self.locations_input.value.split(","):
            cleaned = part.strip()[:MAX_LOCATION_LEN]
            if cleaned and cleaned.lower() not in {x.lower() for x in locs}:
                locs.append(cleaned)
            if len(locs) >= MAX_LOCATIONS_PER_RULE:
                break

        try:
            min_rem = int(self.min_remaining_input.value.strip() or "0")
        except ValueError:
            await interaction.response.send_message("Min remaining minutes must be a whole number.", ephemeral=True)
            return
        min_rem = max(0, min(180, min_rem))

        try:
            cooldown = int(self.cooldown_input.value.strip() or "0")
        except ValueError:
            await interaction.response.send_message("Cooldown minutes must be a whole number.", ephemeral=True)
            return
        cooldown = max(0, min(1440, cooldown))

        self.editor.name = name
        self.editor.locations = locs
        self.editor.min_remaining_minutes = min_rem
        self.editor.cooldown_minutes = cooldown
        self.editor.rebuild()
        await interaction.response.edit_message(view=self.editor)


class QuietHoursModal(ui.Modal, title="Quiet Hours (Do Not Disturb)"):
    enabled_input = ui.TextInput(
        label="Enable quiet hours? (yes / no)",
        max_length=5,
        placeholder="yes or no",
    )
    start_input = ui.TextInput(
        label="Start time (24h HH:MM)",
        max_length=5,
        placeholder="23:00",
    )
    end_input = ui.TextInput(
        label="End time (24h HH:MM)",
        max_length=5,
        placeholder="07:00",
    )
    offset_input = ui.TextInput(
        label="UTC offset (e.g. +1, -5, +05:30, 0)",
        max_length=10,
        placeholder="0",
    )

    def __init__(self, dashboard: FissureDashboardView, current: QuietHours) -> None:
        super().__init__(timeout=180)
        self.dashboard = dashboard
        self.enabled_input.default = "yes" if current.enabled else "no"
        self.start_input.default = f"{current.start_hour:02d}:{current.start_minute:02d}"
        self.end_input.default = f"{current.end_hour:02d}:{current.end_minute:02d}"
        sign = "+" if current.utc_offset_minutes >= 0 else "-"
        oh, om = divmod(abs(current.utc_offset_minutes), 60)
        self.offset_input.default = f"{sign}{oh}" if om == 0 else f"{sign}{oh}:{om:02d}"

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.dashboard.interaction_check(interaction):
            return
        raw_enabled = self.enabled_input.value.strip().lower()
        if raw_enabled in ("yes", "y", "true", "on", "1"):
            enabled = True
        elif raw_enabled in ("no", "n", "false", "off", "0"):
            enabled = False
        else:
            await interaction.response.send_message("Enter `yes` or `no` for enabling quiet hours.", ephemeral=True)
            return

        try:
            sh, sm = parse_hhmm(self.start_input.value)
            eh, em = parse_hhmm(self.end_input.value)
            offset_mins = parse_offset_string(self.offset_input.value)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        qh = QuietHours(
            enabled=enabled,
            start_hour=sh,
            start_minute=sm,
            end_hour=eh,
            end_minute=em,
            utc_offset_minutes=offset_mins,
        )
        await self.dashboard.cog.set_user_quiet_hours(interaction.user.id, qh)
        await self.dashboard.refresh(interaction)


class ImportRulesModal(ui.Modal, title="Import VW1 Share Code"):
    code_input = ui.TextInput(
        label="Paste VW1:... share code",
        style=discord.TextStyle.paragraph,
        max_length=4000,
        placeholder="VW1:...",
    )
    mode_input = ui.TextInput(
        label="Mode: append or replace",
        required=False,
        max_length=10,
        default="append",
    )

    def __init__(self, dashboard: FissureDashboardView) -> None:
        super().__init__(timeout=180)
        self.dashboard = dashboard

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.dashboard.interaction_check(interaction):
            return
        max_rules = await self.dashboard.cog.config.max_rules_per_user()
        mode = self.mode_input.value.strip().lower() or "append"
        if mode not in ("append", "replace"):
            await interaction.response.send_message("Mode must be `append` or `replace`.", ephemeral=True)
            return

        try:
            imported = decode_rules_code(self.code_input.value, max_rules=max_rules)
        except ValueError as exc:
            await interaction.response.send_message(f"Invalid share code: {exc}", ephemeral=True)
            return

        settings = await self.dashboard.cog.get_or_create_user(interaction.user.id)
        had_rules = bool(settings.rules)
        if mode == "replace":
            new_rules = imported[:max_rules]
        else:
            remaining = max_rules - len(settings.rules)
            if remaining <= 0:
                await interaction.response.send_message(
                    f"You already have the maximum of {max_rules} rules. Delete some or choose `replace`.",
                    ephemeral=True,
                )
                return
            new_rules = settings.rules + imported[:remaining]

        settings.rules = new_rules
        await self.dashboard.cog.save_user(settings)
        self.dashboard.selected_rule_id = new_rules[0].id if new_rules else None
        await self.dashboard.refresh(interaction)
        if not had_rules:
            await self.dashboard.cog.maybe_auto_test_dm(interaction)


class ArbitrationFilterModal(ui.Modal, title="Arbitration Yield & Mission Filters"):
    min_ve_input = ui.TextInput(
        label="Min Est. VE/min (0 = any, e.g. 10.0)",
        required=False,
        max_length=6,
        placeholder="0",
    )
    missions_input = ui.TextInput(
        label="Missions (comma-separated, empty = any)",
        required=False,
        max_length=150,
        placeholder="e.g. Interception, Mirror Defense, Defense",
    )

    def __init__(self, extras_view: FissureDashboardView | ExtrasSettingsView, current: ArbitrationPrefs) -> None:
        super().__init__(timeout=180)
        self.extras_view = extras_view
        self.min_ve_input.default = str(current.min_ve_per_min) if current.min_ve_per_min > 0 else "0"
        self.missions_input.default = ", ".join(current.missions)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.extras_view.interaction_check(interaction):
            return
        try:
            min_ve = float((self.min_ve_input.value or "0").strip())
        except ValueError:
            await interaction.response.send_message("Min VE/min must be a number (e.g. `10` or `12.5`).", ephemeral=True)
            return
        min_ve = max(0.0, min(50.0, min_ve))
        missions = tuple(
            m.strip()[:40] for m in self.missions_input.value.split(",") if m.strip()
        )
        settings = await self.extras_view.cog.get_or_create_user(interaction.user.id)
        cur = settings.extras.arbitration
        await self.extras_view.cog.update_user_extras(
            interaction.user.id,
            arbitration=ArbitrationPrefs(
                enabled=cur.enabled,
                tiers=cur.tiers,
                min_ve_per_min=min_ve,
                missions=missions,
            ),
        )
        await self.extras_view.refresh(interaction)


class CycleSettingsModal(ui.Modal, title="Plains Night & Baro Lead Times"):
    cetus_lead_input = ui.TextInput(
        label="Plains of Eidolon Night lead mins (0–30)",
        required=False,
        max_length=4,
        placeholder="5",
    )
    baro_depart_input = ui.TextInput(
        label="Baro departure reminder hours (0–24)",
        required=False,
        max_length=4,
        placeholder="2",
    )

    def __init__(
        self,
        extras_view: FissureDashboardView | ExtrasSettingsView,
        cycles: CyclePrefs,
        baro: BaroPrefs,
    ) -> None:
        super().__init__(timeout=180)
        self.extras_view = extras_view
        self.cetus_lead_input.default = str(cycles.cetus_night_lead_minutes)
        self.baro_depart_input.default = str(baro.before_departure_hours)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.extras_view.interaction_check(interaction):
            return
        try:
            cetus_lead = max(0, min(30, int((self.cetus_lead_input.value or "5").strip())))
            baro_hours = max(0, min(24, int((self.baro_depart_input.value or "2").strip())))
        except ValueError:
            await interaction.response.send_message("Lead times must be whole numbers.", ephemeral=True)
            return
        settings = await self.extras_view.cog.get_or_create_user(interaction.user.id)
        cur_c = settings.extras.cycles
        cur_b = settings.extras.baro
        await self.extras_view.cog.update_user_extras(
            interaction.user.id,
            baro=BaroPrefs(enabled=cur_b.enabled, before_departure_hours=baro_hours),
            cycles=CyclePrefs(
                enabled=cur_c.enabled,
                cetus_night_lead_minutes=cetus_lead,
                cetus_night=cur_c.cetus_night,
                cetus_day=cur_c.cetus_day,
                cambion_states=cur_c.cambion_states,
                vallis_states=cur_c.vallis_states,
                duviri_states=cur_c.duviri_states,
            ),
        )
        await self.extras_view.refresh(interaction)
