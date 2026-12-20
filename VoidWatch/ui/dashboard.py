"""Main server-only Components V2 dashboard for personal fissure & world alerts."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import discord
from discord import ui

from ..core.models import AlertRule, UserSettings, decode_rules_code, encode_rules_code
from ..core.worldstate_data import META_PRESETS
from .active_browser import ActiveFissuresView
from .base import (
    ALERT_WARN_ACCENT,
    DEFAULT_ACCENT,
    _GuardedPanelView,
    _make_button,
    _truncate_text,
)
from .extras_view import ExtrasSettingsView, MissedRecapView
from .modals import ImportRulesModal, QuietHoursModal
from .rule_editor import RuleEditorView

if TYPE_CHECKING:
    from ..commands.cog import VoidWatch


class FissureDashboardView(_GuardedPanelView):
    """Main Components V2 dashboard for managing personal DM alerts."""

    def __init__(
        self,
        cog: VoidWatch,
        author_id: int,
        guild_id: int,
        *,
        settings: UserSettings,
        selected_rule_id: str | None = None,
        max_rules: int = 10,
    ) -> None:
        super().__init__(cog, author_id, guild_id)
        self.settings = settings
        self.max_rules = max_rules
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

    def _status_block(self) -> tuple[str, int]:
        now = time.time()
        s = self.settings
        accent = DEFAULT_ACCENT
        warnings: list[str] = []

        if s.dm_paused:
            accent = ALERT_WARN_ACCENT
            state = "**DMs Paused (Delivery Failed)**"
            warnings.append(
                "⚠️ Your DMs were auto-paused after repeated `50007` (closed DM) errors. "
                "Enable DMs from server members, then click **Test DM & Re-enable**."
            )
        elif s.paused:
            state = "**Paused**"
        elif s.snooze_until > now:
            state = f"**Snoozed** until <t:{s.snooze_until}:t> (<t:{s.snooze_until}:R>)"
        elif not s.has_any_subscription():
            state = "**Idle** (no enabled rules or world alerts)"
        else:
            state = "**Active** (DM-only alerts enabled)"

        active_fissures = self.cog.poller.get_active_fissures()
        live_matches = len(self.cog.matcher.match_for_user(self.author_id, active_fissures, ignore_time=True))
        style_label = "Detailed" if s.dm_style == "detailed" else "Compact"
        qh_label = s.quiet_hours.format_window()
        extras_count = len(s.extras.needed_sources())

        missed = self.cog.get_missed_alerts(self.author_id)
        missed_active = sum(1 for m in missed if m.fissure.expiry_ts > now)
        missed_note = f" • Missed recap: **{len(missed)}** ({missed_active} still active)" if missed else ""

        lines = [
            "### VoidWatch Dashboard (DM-Only)",
            f"Status: {state} • Style: `{style_label}` • Quiet Hours: `{qh_label}`",
            f"Rules: **{len(s.rules)}/{self.max_rules}** • Matches active: **{live_matches}** • World feeds: **{extras_count}**{missed_note}",
        ]
        if warnings:
            lines.extend(warnings)
        return "\n".join(lines), accent

    def _preset_options(self) -> tuple[list[discord.SelectOption], dict[str, tuple[str, str]]]:
        """Return `(options, lookup)` combining built-in and current server custom presets."""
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

    def rebuild(self) -> None:
        self.clear_items()
        header, accent = self._status_block()
        container = ui.Container(accent_colour=accent)
        container.add_item(ui.TextDisplay(_truncate_text(header)))
        container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        now = time.time()
        if not self.settings.rules:
            rules_text = "No fissure rules yet. Click **Add Rule** or pick a **Preset** below (or configure **World Alerts**)."
        else:
            rule_lines: list[str] = []
            for idx, r in enumerate(self.settings.rules, start=1):
                marker = "▸ " if r.id == self.selected_rule_id else ""
                mute_until = self.settings.rule_mutes.get(r.id, 0)
                mute_tag = f" *(muted <t:{mute_until}:R>)*" if mute_until > now else ""
                rule_lines.append(f"{marker}{idx}. {r.summary()}{mute_tag}")
            rules_text = _truncate_text("\n".join(rule_lines), limit=2200)

        container.add_item(ui.TextDisplay(rules_text))

        # Rule selector (only if user has rules)
        if self.settings.rules:
            rule_select = ui.Select(
                placeholder="Select a rule to edit, toggle, or delete",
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

        has_selected = self.selected_rule_id is not None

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

        async def _active_now(interaction: discord.Interaction) -> None:
            self.stop()
            browser = ActiveFissuresView(
                self.cog,
                self.author_id,
                self.guild_id,
                initial_filter="matching",
                from_dashboard=True,
            )
            browser.message = interaction.message
            await interaction.response.edit_message(view=browser)

        container.add_item(
            ui.ActionRow(
                _make_button(
                    "Add Rule",
                    _add_rule,
                    style=discord.ButtonStyle.success,
                    disabled=(len(self.settings.rules) >= self.max_rules),
                ),
                _make_button("Edit", _edit_rule, disabled=not has_selected),
                _make_button("Toggle", _toggle_rule, disabled=not has_selected),
                _make_button("Delete", _delete_rule, style=discord.ButtonStyle.danger, disabled=not has_selected),
                _make_button("Active Now", _active_now, style=discord.ButtonStyle.primary),
            )
        )

        # Row 2: Global controls
        is_paused = self.settings.paused or self.settings.snooze_until > time.time()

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

        test_label = "Test DM & Re-enable" if self.settings.dm_paused else "Test DM"
        style_btn_label = "Style: Detailed" if self.settings.dm_style == "detailed" else "Style: Compact"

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
                    style=discord.ButtonStyle.primary if self.settings.dm_paused else discord.ButtonStyle.secondary,
                ),
                _make_button(style_btn_label, _toggle_style),
                _make_button("Quiet Hours", _quiet_hours),
                _make_button("Share / Import", _export_or_import),
            )
        )

        # Row 3: World Alerts & Missed Recap
        missed_count = len(self.cog.get_missed_alerts(self.author_id))

        async def _open_extras(interaction: discord.Interaction) -> None:
            settings = await self.cog.get_or_create_user(self.author_id)
            self.stop()
            extras_view = ExtrasSettingsView(self.cog, self.author_id, self.guild_id, settings=settings)
            extras_view.message = interaction.message
            await interaction.response.edit_message(view=extras_view)

        async def _open_missed(interaction: discord.Interaction) -> None:
            self.stop()
            recap = MissedRecapView(self.cog, self.author_id, self.guild_id)
            recap.message = interaction.message
            await interaction.response.edit_message(view=recap)

        container.add_item(
            ui.ActionRow(
                _make_button("World Alerts (Arbi/Baro/Cycles)", _open_extras, style=discord.ButtonStyle.primary),
                _make_button(
                    f"Missed Recap ({missed_count})" if missed_count else "Missed Recap",
                    _open_missed,
                    style=discord.ButtonStyle.secondary,
                ),
            )
        )

        # Row 4: Built-in + Server Custom Preset selector
        preset_options, preset_lookup = self._preset_options()
        preset_select = ui.Select(
            placeholder="Quick-add a Meta or Server Preset...",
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
        self.add_item(container)
