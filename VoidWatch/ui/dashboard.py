"""Simple, clean 4-tab Components V2 dashboard for VoidWatch."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import discord
from discord import ui

from ..core.arbi_data import (
    CAMBION_STATES,
    DUVIRI_STATES,
    INVASION_REWARD_LABELS,
    INVASION_REWARD_OPTIONS,
    VALLIS_STATES,
)
from ..core.models import (
    AlertRule,
    ArbitrationPrefs,
    BaroPrefs,
    CyclePrefs,
    InvasionPrefs,
    UserSettings,
    decode_rules_code,
    encode_rules_code,
)
from ..core.worldstate_data import META_PRESETS
from .active_browser import ActiveFissuresView
from .base import (
    ALERT_WARN_ACCENT,
    DEFAULT_ACCENT,
    _GuardedPanelView,
    _make_button,
    _truncate_text,
)
from .extras_view import MissedRecapView
from .modals import (
    ArbitrationFilterModal,
    CycleSettingsModal,
    ImportRulesModal,
    QuietHoursModal,
)
from .rule_editor import RuleEditorView

if TYPE_CHECKING:
    from ..commands.cog import VoidWatch

_TABS: tuple[tuple[str, str], ...] = (
    ("fissures", "Fissures"),
    ("arbitrations", "Arbitrations"),
    ("world", "World"),
    ("settings", "Settings"),
)

_ARBI_TIER_GUIDE = (
    "-# Typical yield: **S** 12–17 VE/m • **A** 10–17 • **B** 7–13 • **C** 7–12 • **D/F** 3–10"
)


class FissureDashboardView(_GuardedPanelView):
    """Unified 4-tab Components V2 dashboard for VoidWatch DM alerts."""

    def __init__(
        self,
        cog: VoidWatch,
        author_id: int,
        guild_id: int,
        *,
        settings: UserSettings,
        selected_rule_id: str | None = None,
        max_rules: int = 10,
        initial_tab: str = "fissures",
    ) -> None:
        super().__init__(cog, author_id, guild_id)
        self.settings = settings
        self.max_rules = max_rules
        self.tab = initial_tab if initial_tab in ("fissures", "arbitrations", "world", "settings") else "fissures"
        if selected_rule_id and any(r.id == selected_rule_id for r in settings.rules):
            self.selected_rule_id: str | None = selected_rule_id
        else:
            self.selected_rule_id = settings.rules[0].id if settings.rules else None
        self.rebuild()

    async def refresh(self, interaction: discord.Interaction) -> None:
        self.settings = await self.cog.get_or_create_user(self.author_id)
        self.max_rules = await self.cog.config.max_rules_per_user()
        if self.selected_rule_id and not any(r.id == self.selected_rule_id for r in self.settings.rules):
            self.selected_rule_id = self.settings.rules[0].id if self.settings.rules else None
        elif self.selected_rule_id is None and self.settings.rules:
            self.selected_rule_id = self.settings.rules[0].id
        self.rebuild()
        await interaction.response.edit_message(view=self)

    def _add_tab_bar(self, container: ui.Container) -> None:
        async def _switch_tab(tab_key: str, interaction: discord.Interaction) -> None:
            self.tab = tab_key
            self.rebuild()
            await interaction.response.edit_message(view=self)

        buttons = [
            _make_button(
                label,
                lambda i, _k=key: _switch_tab(_k, i),
                style=discord.ButtonStyle.primary if self.tab == key else discord.ButtonStyle.secondary,
            )
            for key, label in _TABS
        ]
        container.add_item(ui.ActionRow(*buttons))

    def _dm_pause_banner(self) -> tuple[str | None, int]:
        if self.settings.dm_paused:
            return (
                "⚠️ **DMs paused** after repeated `50007` (closed DM) errors — "
                "enable DMs from server members, then use **Settings → Test DM & Re-enable**.",
                ALERT_WARN_ACCENT,
            )
        return None, DEFAULT_ACCENT

    def _preset_options(self) -> tuple[list[discord.SelectOption], dict[str, tuple[str, str]]]:
        options: list[discord.SelectOption] = []
        lookup: dict[str, tuple[str, str]] = {}
        for key, p in META_PRESETS.items():
            opt_val = f"builtin:{key}"
            options.append(
                discord.SelectOption(
                    label=p["label"][:100],
                    value=opt_val,
                    description=p["description"][:100],
                )
            )
            lookup[opt_val] = ("builtin", key)

        guild_cfg = self.cog._allowed_guilds_cache.get(str(self.guild_id)) or {}
        custom = guild_cfg.get("custom_presets") or {}
        if isinstance(custom, dict):
            for key, p in list(custom.items())[: 25 - len(options)]:
                if not isinstance(p, dict) or not p.get("code"):
                    continue
                opt_val = f"custom:{key}"
                label = f"[Server] {p.get('label', key)}"[:100]
                desc = str(p.get("description") or "Server preset")[:100]
                options.append(discord.SelectOption(label=label, value=opt_val, description=desc))
                lookup[opt_val] = ("custom", str(p["code"]))
        return options, lookup

    # ------------------------------------------------------------------
    # Tab 1: Fissures
    # ------------------------------------------------------------------

    def _build_fissures_tab(self, container: ui.Container, warning: str | None) -> None:
        now = time.time()
        active_fissures = self.cog.poller.get_active_fissures()
        live_matches = len(self.cog.matcher.match_for_user(self.author_id, active_fissures, ignore_time=True))

        header = f"### VoidWatch — Fissure Rules ({len(self.settings.rules)}/{self.max_rules})\n"
        header += f"-# Matching active right now: **{live_matches}**"
        if warning:
            header += f"\n{warning}"
        container.add_item(ui.TextDisplay(_truncate_text(header)))
        container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        if not self.settings.rules:
            container.add_item(
                ui.TextDisplay("No fissure rules yet — click **+ New Rule** or pick a **Preset** below.")
            )
        else:
            rule_lines: list[str] = []
            for idx, r in enumerate(self.settings.rules, start=1):
                marker = "▸ " if r.id == self.selected_rule_id else ""
                mute_until = self.settings.rule_mutes.get(r.id, 0)
                mute_tag = f" *(muted <t:{mute_until}:R>)*" if mute_until > now else ""
                rule_lines.append(f"{marker}{idx}. {r.summary()}{mute_tag}")
            container.add_item(ui.TextDisplay(_truncate_text("\n".join(rule_lines), limit=2200)))

            rule_select = ui.Select(
                placeholder="Select a rule to edit, toggle, or delete...",
                min_values=1,
                max_values=1,
                options=[
                    discord.SelectOption(
                        label=f"{idx}. {r.name}"[:100],
                        value=r.id,
                        description=("Enabled" if r.enabled else "Disabled"),
                        default=(r.id == self.selected_rule_id),
                    )
                    for idx, r in enumerate(self.settings.rules[:25], start=1)
                ],
            )

            async def _on_select(interaction: discord.Interaction) -> None:
                self.selected_rule_id = rule_select.values[0]
                self.rebuild()
                await interaction.response.edit_message(view=self)

            rule_select.callback = _on_select
            container.add_item(ui.ActionRow(rule_select))

        async def _add_rule(interaction: discord.Interaction) -> None:
            if len(self.settings.rules) >= self.max_rules:
                await interaction.response.send_message(
                    f"You already have the maximum of {self.max_rules} rules.",
                    ephemeral=True,
                )
                return
            self.stop()
            editor = RuleEditorView(self.cog, self.author_id, self.guild_id)
            editor.message = interaction.message
            await interaction.response.edit_message(view=editor)

        async def _live_now(interaction: discord.Interaction) -> None:
            self.stop()
            browser = ActiveFissuresView(
                self.cog,
                self.author_id,
                self.guild_id,
                initial_filter="matching",
                from_dashboard=True,
                back_tab="fissures",
            )
            browser.message = interaction.message
            await interaction.response.edit_message(view=browser)

        row_buttons: list[ui.Item[Any]] = [
            _make_button(
                "+ New Rule",
                _add_rule,
                style=discord.ButtonStyle.success,
                disabled=(len(self.settings.rules) >= self.max_rules),
            )
        ]

        if self.settings.rules:
            has_selected = self.selected_rule_id is not None

            async def _edit_rule(interaction: discord.Interaction) -> None:
                target = next((r for r in self.settings.rules if r.id == self.selected_rule_id), None)
                if target is None:
                    await interaction.response.send_message("Select a rule first.", ephemeral=True)
                    return
                self.stop()
                editor = RuleEditorView(self.cog, self.author_id, self.guild_id, existing_rule=target)
                editor.message = interaction.message
                await interaction.response.edit_message(view=editor)

            async def _toggle_rule(interaction: discord.Interaction) -> None:
                settings = await self.cog.get_or_create_user(self.author_id)
                for idx, r in enumerate(settings.rules):
                    if r.id == self.selected_rule_id:
                        settings.rules[idx] = AlertRule(
                            id=r.id,
                            name=r.name,
                            modes=r.modes,
                            tiers=r.tiers,
                            missions=r.missions,
                            exclude_missions=r.exclude_missions,
                            locations=r.locations,
                            min_remaining_minutes=r.min_remaining_minutes,
                            cooldown_minutes=r.cooldown_minutes,
                            enabled=not r.enabled,
                        )
                        await self.cog.save_user(settings)
                        break
                await self.refresh(interaction)

            async def _delete_rule(interaction: discord.Interaction) -> None:
                settings = await self.cog.get_or_create_user(self.author_id)
                settings.rules = [r for r in settings.rules if r.id != self.selected_rule_id]
                if self.selected_rule_id:
                    settings.rule_mutes.pop(self.selected_rule_id, None)
                await self.cog.save_user(settings)
                self.selected_rule_id = settings.rules[0].id if settings.rules else None
                await self.refresh(interaction)

            row_buttons.extend(
                [
                    _make_button("Edit", _edit_rule, disabled=not has_selected),
                    _make_button("On / Off", _toggle_rule, disabled=not has_selected),
                    _make_button("Delete", _delete_rule, style=discord.ButtonStyle.danger, disabled=not has_selected),
                ]
            )

        row_buttons.append(_make_button("Live Now", _live_now, style=discord.ButtonStyle.primary))
        container.add_item(ui.ActionRow(*row_buttons))

        # Quick-add presets dropdown
        preset_options, preset_lookup = self._preset_options()
        preset_select = ui.Select(
            placeholder="Quick-add a preset...",
            min_values=1,
            max_values=1,
            options=preset_options,
        )

        async def _on_preset(interaction: discord.Interaction) -> None:
            selected = preset_select.values[0]
            entry = preset_lookup.get(selected)
            if entry is None:
                await interaction.response.send_message("Unknown preset.", ephemeral=True)
                return
            kind, value = entry
            settings = await self.cog.get_or_create_user(self.author_id)
            had_rules = bool(settings.rules)
            max_rules = await self.cog.config.max_rules_per_user()
            if len(settings.rules) >= max_rules:
                await interaction.response.send_message(
                    f"You already have the maximum of {max_rules} rules.",
                    ephemeral=True,
                )
                return
            if kind == "builtin":
                preset = META_PRESETS[value]
                new_rules = [AlertRule.from_dict(preset["rule"], assign_new_id=True)]
            else:
                try:
                    decoded = decode_rules_code(value, max_rules=max_rules)
                except ValueError as exc:
                    await interaction.response.send_message(f"Server preset is invalid: {exc}", ephemeral=True)
                    return
                remaining = max_rules - len(settings.rules)
                new_rules = decoded[:remaining]

            settings.rules.extend(new_rules)
            await self.cog.save_user(settings)
            self.selected_rule_id = new_rules[0].id
            await self.refresh(interaction)
            if not had_rules:
                await self.cog.maybe_auto_test_dm(interaction)

        preset_select.callback = _on_preset
        container.add_item(ui.ActionRow(preset_select))

    # ------------------------------------------------------------------
    # Tab 2: Arbitrations (1-Click S / A / B / C / D-F Tiers)
    # ------------------------------------------------------------------

    async def toggle_arbi_tiers(
        self,
        interaction: discord.Interaction,
        tiers_to_toggle: tuple[str, ...],
    ) -> None:
        """Toggle one or more Arbitration tiers and auto-enable/disable alerts."""
        settings = await self.cog.get_or_create_user(self.author_id)
        cur = settings.extras.arbitration
        # When alerts are currently OFF, clicking a tier starts fresh from just that tier
        active = set(cur.tiers) if cur.enabled else set()
        if all(t in active for t in tiers_to_toggle):
            active.difference_update(tiers_to_toggle)
        else:
            active.update(tiers_to_toggle)
        ordered = tuple(t for t in ("S", "A", "B", "C", "D", "F") if t in active)
        await self.cog.update_user_extras(
            self.author_id,
            arbitration=ArbitrationPrefs(
                enabled=bool(ordered),
                tiers=ordered,
                min_ve_per_min=cur.min_ve_per_min,
                missions=cur.missions,
            ),
        )
        await self.refresh(interaction)

    def _build_arbitrations_tab(self, container: ui.Container, warning: str | None) -> None:
        now = time.time()
        arbi = self.settings.extras.arbitration
        tier_set = set(arbi.tiers)

        status_txt = f"**ON** (`{' / '.join(arbi.tiers) if arbi.tiers else 'Any'}`)" if arbi.enabled else "**OFF**"
        filter_bits: list[str] = []
        if arbi.min_ve_per_min > 0:
            filter_bits.append(f"min **{arbi.min_ve_per_min:.1f} VE/min**")
        if arbi.missions:
            filter_bits.append(", ".join(arbi.missions))
        filter_line = f" • Filters: {' | '.join(filter_bits)}" if filter_bits else ""

        header = f"### VoidWatch — Arbitration Alerts\nStatus: {status_txt}{filter_line}\nTap any tier below to toggle DM alerts for it (auto-turns ON)."
        if warning:
            header += f"\n{warning}"
        container.add_item(ui.TextDisplay(_truncate_text(header)))
        container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        live = self.cog.extras_poller.current_arbi
        body_lines: list[str] = []
        if live is not None and live.expiry_ts > now:
            body_lines.append(
                f"**Live:** `[{live.tier}]` **{live.location_display}** — {live.mission_type} • "
                f"**{live.ve_min_low:.1f}–{live.ve_min_high:.1f} VE/min** • Ends <t:{live.expiry_ts}:R>"
            )
        else:
            body_lines.append("**Live:** *Not cached yet — turns on automatically once a tier is active.*")

        next_sa = next(
            (a for a in self.cog.extras_poller.upcoming_arbis if a.tier in ("S", "A") and a.expiry_ts > now),
            None,
        )
        if next_sa is not None:
            body_lines.append(
                f"**Next S/A:** `[{next_sa.tier}]` **{next_sa.location_display}** — "
                f"**{next_sa.ve_min_low:.1f}–{next_sa.ve_min_high:.1f} VE/min** • <t:{next_sa.activation_ts}:R>"
            )
        body_lines.append(_ARBI_TIER_GUIDE)
        container.add_item(ui.TextDisplay(_truncate_text("\n".join(body_lines), limit=1600)))

        # Row 1: Direct 1-click tier toggles
        def _tier_btn(label: str, group: tuple[str, ...]) -> ui.Button:
            is_on = arbi.enabled and all(t in tier_set for t in group)
            return _make_button(
                label,
                lambda i, _g=group: self.toggle_arbi_tiers(i, _g),
                style=discord.ButtonStyle.success if is_on else discord.ButtonStyle.secondary,
            )

        container.add_item(
            ui.ActionRow(
                _tier_btn("S", ("S",)),
                _tier_btn("A", ("A",)),
                _tier_btn("B", ("B",)),
                _tier_btn("C", ("C",)),
                _tier_btn("D / F", ("D", "F")),
            )
        )

        # Row 2: Master toggle, optional filters, full schedule
        async def _toggle_master(i: discord.Interaction) -> None:
            cur = self.settings.extras.arbitration
            new_enabled = not cur.enabled
            new_tiers = cur.tiers if cur.tiers else ("S", "A")
            await self.cog.update_user_extras(
                self.author_id,
                arbitration=ArbitrationPrefs(
                    enabled=new_enabled,
                    tiers=new_tiers,
                    min_ve_per_min=cur.min_ve_per_min,
                    missions=cur.missions,
                ),
            )
            await self.refresh(i)

        async def _open_filters(i: discord.Interaction) -> None:
            await i.response.send_modal(ArbitrationFilterModal(self, self.settings.extras.arbitration))

        async def _open_schedule(i: discord.Interaction) -> None:
            self.stop()
            browser = ActiveFissuresView(
                self.cog,
                self.author_id,
                self.guild_id,
                initial_filter="arbitration",
                from_dashboard=True,
                back_tab="arbitrations",
            )
            browser.message = i.message
            await i.response.edit_message(view=browser)

        container.add_item(
            ui.ActionRow(
                _make_button(
                    f"Alerts: {'ON' if arbi.enabled else 'OFF'}",
                    _toggle_master,
                    style=discord.ButtonStyle.success if arbi.enabled else discord.ButtonStyle.secondary,
                ),
                _make_button("VE/min & Mission", _open_filters),
                _make_button("Schedule", _open_schedule, style=discord.ButtonStyle.primary),
            )
        )

    # ------------------------------------------------------------------
    # Tab 3: World Alerts (Baro, Rare Invasions, Cycles)
    # ------------------------------------------------------------------

    def _build_world_tab(self, container: ui.Container, warning: str | None) -> None:
        ex = self.settings.extras
        inv = ex.invasions
        baro = ex.baro
        cy = ex.cycles

        inv_txt = ", ".join(INVASION_REWARD_LABELS.get(r, r) for r in inv.rewards) if inv.enabled and inv.rewards else "OFF"
        plains_parts: list[str] = []
        if cy.enabled:
            if cy.cetus_night:
                plains_parts.append(
                    f"Night (-{cy.cetus_night_lead_minutes}m)" if cy.cetus_night_lead_minutes > 0 else "Night (on start)"
                )
            if cy.cetus_day:
                plains_parts.append("Day")
        plains_live = self.cog.extras_poller.cycles.get("cetus")
        plains_live_txt = (
            f" *(live: {plains_live.state.title()}, ends <t:{plains_live.expiry_ts}:R>)*"
            if plains_live is not None and plains_live.expiry_ts > time.time()
            else ""
        )
        plains_txt = (", ".join(plains_parts) if plains_parts else "OFF") + plains_live_txt

        cy_parts: list[str] = []
        if cy.enabled:
            if cy.cambion_states:
                cy_parts.append(f"Cambion: {'/'.join(cy.cambion_states)}")
            if cy.vallis_states:
                cy_parts.append(f"Vallis: {'/'.join(cy.vallis_states)}")
            if cy.duviri_states:
                cy_parts.append(f"Duviri: {'/'.join(cy.duviri_states)}")
        cy_txt = "; ".join(cy_parts) if cy_parts else "OFF"
        baro_txt = f"ON (arrival + {baro.before_departure_hours}h before exit)" if baro.enabled else "OFF"

        header = "### VoidWatch — World Alerts"
        if warning:
            header += f"\n{warning}"
        container.add_item(ui.TextDisplay(header))
        container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        container.add_item(
            ui.TextDisplay(
                f"**Baro Ki'Teer:** {baro_txt}\n"
                f"**Rare Invasions:** {inv_txt}\n"
                f"**Plains of Eidolon:** {plains_txt}\n"
                f"**Other Cycles:** {cy_txt}"
            )
        )

        async def _toggle_baro(i: discord.Interaction) -> None:
            cur = self.settings.extras.baro
            await self.cog.update_user_extras(
                self.author_id,
                baro=BaroPrefs(not cur.enabled, cur.before_departure_hours),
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

        async def _open_timers(i: discord.Interaction) -> None:
            await i.response.send_modal(CycleSettingsModal(self, self.settings.extras.cycles, self.settings.extras.baro))

        container.add_item(
            ui.ActionRow(
                _make_button(
                    f"Baro: {'ON' if baro.enabled else 'OFF'}",
                    _toggle_baro,
                    style=discord.ButtonStyle.success if baro.enabled else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    f"Plains Night: {'ON' if cy.cetus_night else 'OFF'}",
                    _toggle_cetus,
                    style=discord.ButtonStyle.success if cy.cetus_night else discord.ButtonStyle.secondary,
                ),
                _make_button("Lead Timers", _open_timers),
            )
        )

        inv_select = ui.Select(
            placeholder="Rare Invasion rewards (auto-enables when selected)",
            min_values=0,
            max_values=len(INVASION_REWARD_OPTIONS),
            options=[
                discord.SelectOption(
                    label=label,
                    value=key,
                    default=(inv.enabled and key in inv.rewards),
                )
                for key, label in INVASION_REWARD_OPTIONS
            ],
        )

        async def _on_inv(i: discord.Interaction) -> None:
            selected = tuple(inv_select.values)
            await self.cog.update_user_extras(
                self.author_id,
                invasions=InvasionPrefs(enabled=bool(selected), rewards=selected),
            )
            await self.refresh(i)

        inv_select.callback = _on_inv
        container.add_item(ui.ActionRow(inv_select))

        cycle_options: list[discord.SelectOption] = [
            discord.SelectOption(
                label="Plains of Eidolon: Night",
                value="cetus:night",
                default=(cy.enabled and cy.cetus_night),
            ),
            discord.SelectOption(
                label="Plains of Eidolon: Day",
                value="cetus:day",
                default=(cy.enabled and cy.cetus_day),
            ),
        ]
        for s in CAMBION_STATES:
            cycle_options.append(
                discord.SelectOption(
                    label=f"Cambion: {s.title()}",
                    value=f"cambion:{s}",
                    default=(cy.enabled and s in cy.cambion_states),
                )
            )
        for s in VALLIS_STATES:
            cycle_options.append(
                discord.SelectOption(
                    label=f"Vallis: {s.title()}",
                    value=f"vallis:{s}",
                    default=(cy.enabled and s in cy.vallis_states),
                )
            )
        for s in DUVIRI_STATES:
            cycle_options.append(
                discord.SelectOption(
                    label=f"Duviri: {s.title()}",
                    value=f"duviri:{s}",
                    default=(cy.enabled and s in cy.duviri_states),
                )
            )

        cycle_select = ui.Select(
            placeholder="World cycles (Plains, Cambion, Vallis, Duviri)",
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
            new_enabled = bool(cetus_night or cetus_day or cambion or vallis or duviri)
            await self.cog.update_user_extras(
                self.author_id,
                cycles=CyclePrefs(
                    enabled=new_enabled,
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

    # ------------------------------------------------------------------
    # Tab 4: Settings & Utilities
    # ------------------------------------------------------------------

    def _build_settings_tab(self, container: ui.Container, warning: str | None) -> None:
        now = time.time()
        s = self.settings
        if s.dm_paused:
            state = "**DMs Paused (Delivery Failed)**"
        elif s.paused:
            state = "**Paused**"
        elif s.snooze_until > now:
            state = f"**Snoozed** until <t:{s.snooze_until}:t> (<t:{s.snooze_until}:R>)"
        elif not s.has_any_subscription():
            state = "**Idle** (no active rules or alerts)"
        else:
            state = "**Active** (DM-only)"

        style_label = "Detailed" if s.dm_style == "detailed" else "Compact"
        qh_label = s.quiet_hours.format_window()
        missed = self.cog.get_missed_alerts(self.author_id)
        missed_active = sum(1 for m in missed if m.fissure.expiry_ts > now)

        header = "### VoidWatch — DM Settings"
        if warning:
            header += f"\n{warning}"
        container.add_item(ui.TextDisplay(header))
        container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        container.add_item(
            ui.TextDisplay(
                f"**Status:** {state}\n"
                f"**DM Style:** `{style_label}` • **Quiet Hours:** `{qh_label}`\n"
                f"**Missed Recap:** `{len(missed)}` saved ({missed_active} still active)"
            )
        )

        is_paused = s.paused or s.snooze_until > now

        async def _toggle_pause(interaction: discord.Interaction) -> None:
            await self.cog.set_user_paused(self.author_id, not is_paused)
            await self.refresh(interaction)

        async def _test_dm(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            outcome = await self.cog.send_test_dm(self.author_id)
            if outcome.sent:
                msg = "Test DM sent! Check your direct messages."
                if self.settings.dm_paused:
                    msg = "Test DM sent and your alerts have been **re-enabled**!"
                await interaction.followup.send(msg, ephemeral=True)
                self.settings = await self.cog.get_or_create_user(self.author_id)
                self.rebuild()
                if self.message is not None:
                    try:
                        await self.message.edit(view=self)
                    except discord.HTTPException:
                        pass
            else:
                await interaction.followup.send(
                    "Could not send a DM. Make sure **Allow direct messages from server members** is enabled.",
                    ephemeral=True,
                )

        async def _toggle_style(interaction: discord.Interaction) -> None:
            new_style = "compact" if self.settings.dm_style == "detailed" else "detailed"
            await self.cog.set_user_style(self.author_id, new_style)
            await self.refresh(interaction)

        async def _quiet_hours(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(QuietHoursModal(self, self.settings.quiet_hours))

        async def _export_or_import(interaction: discord.Interaction) -> None:
            if not self.settings.rules:
                await interaction.response.send_modal(ImportRulesModal(self))
                return
            try:
                code = encode_rules_code(self.settings.rules)
            except ValueError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
            helper_view = ui.LayoutView(timeout=120)
            c = ui.Container(accent_colour=DEFAULT_ACCENT)
            c.add_item(ui.TextDisplay(f"### Export Rules\nCopy this share code:\n```{code}```"))

            async def _open_import(btn_interaction: discord.Interaction) -> None:
                await btn_interaction.response.send_modal(ImportRulesModal(self))

            c.add_item(ui.ActionRow(_make_button("Import Code", _open_import, style=discord.ButtonStyle.primary)))
            helper_view.add_item(c)
            await interaction.response.send_message(
                view=helper_view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        async def _open_missed(interaction: discord.Interaction) -> None:
            self.stop()
            recap = MissedRecapView(self.cog, self.author_id, self.guild_id)
            recap.message = interaction.message
            await interaction.response.edit_message(view=recap)

        test_label = "Test DM & Re-enable" if s.dm_paused else "Test DM"
        container.add_item(
            ui.ActionRow(
                _make_button(
                    "Resume" if is_paused else "Pause All",
                    _toggle_pause,
                    style=discord.ButtonStyle.success if is_paused else discord.ButtonStyle.secondary,
                ),
                _make_button(
                    test_label,
                    _test_dm,
                    style=discord.ButtonStyle.primary if s.dm_paused else discord.ButtonStyle.secondary,
                ),
                _make_button(f"Style: {style_label}", _toggle_style),
                _make_button("Quiet Hours", _quiet_hours),
            )
        )
        container.add_item(
            ui.ActionRow(
                _make_button("Share / Import Rules", _export_or_import),
                _make_button(
                    f"Missed Recap ({len(missed)})" if missed else "Missed Recap",
                    _open_missed,
                ),
            )
        )

    # ------------------------------------------------------------------
    # Root Builder
    # ------------------------------------------------------------------

    def rebuild(self) -> None:
        self.clear_items()
        warning, accent = self._dm_pause_banner()
        container = ui.Container(accent_colour=accent)
        self._add_tab_bar(container)

        if self.tab == "arbitrations":
            self._build_arbitrations_tab(container, warning)
        elif self.tab == "world":
            self._build_world_tab(container, warning)
        elif self.tab == "settings":
            self._build_settings_tab(container, warning)
        else:
            self._build_fissures_tab(container, warning)

        self.add_item(container)
