"""Interactive Components V2 alert rule creation and editing panel."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import ui

from ..core.models import AlertRule
from ..core.worldstate_data import (
    ENDLESS_MISSIONS,
    FAST_MISSIONS,
    MISSION_TYPES,
    MODE_LABELS,
    MODES,
    TIERS,
)
from .base import DEFAULT_ACCENT, _GuardedPanelView, _make_button, _truncate_text
from .modals import RuleDetailsModal

if TYPE_CHECKING:
    from ..commands.cog import VoidWatch


class RuleEditorView(_GuardedPanelView):
    """Interactive rule creation/editing panel using Components V2."""

    def __init__(
        self,
        cog: VoidWatch,
        author_id: int,
        guild_id: int,
        *,
        existing_rule: AlertRule | None = None,
    ) -> None:
        super().__init__(cog, author_id, guild_id)
        self.existing_id: str | None = existing_rule.id if existing_rule else None
        self.name: str = existing_rule.name if existing_rule else "New Rule"
        self.modes: list[str] = list(existing_rule.modes) if existing_rule else []
        self.tiers: list[str] = list(existing_rule.tiers) if existing_rule else []
        self.missions: list[str] = list(existing_rule.missions) if existing_rule else []
        self.exclude_missions: list[str] = list(existing_rule.exclude_missions) if existing_rule else []
        self.locations: list[str] = list(existing_rule.locations) if existing_rule else []
        self.min_remaining_minutes: int = existing_rule.min_remaining_minutes if existing_rule else 15
        self.cooldown_minutes: int = existing_rule.cooldown_minutes if existing_rule else 0
        self.enabled: bool = existing_rule.enabled if existing_rule else True
        self.rebuild()

    def build_rule(self) -> AlertRule:
        return AlertRule(
            id=self.existing_id or AlertRule.new_id(),
            name=self.name,
            modes=tuple(self.modes),
            tiers=tuple(self.tiers),
            missions=tuple(self.missions),
            exclude_missions=tuple(self.exclude_missions),
            locations=tuple(self.locations),
            min_remaining_minutes=self.min_remaining_minutes,
            cooldown_minutes=self.cooldown_minutes,
            enabled=self.enabled,
        )

    def rebuild(self) -> None:
        self.clear_items()
        rule = self.build_rule()
        active = self.cog.poller.get_active_fissures()
        live_matches = sum(1 for f in active if rule.matches_fissure(f, ignore_time=True))

        title = "Edit Alert Rule" if self.existing_id else "Create Alert Rule"
        preview = (
            f"### {title}\n"
            f"{rule.summary()}\n"
            f"-# Leave Mode, Tier, or Mission empty to match **Any**. "
            f"Matches **{live_matches}** currently active fissure(s)."
        )

        container = ui.Container(accent_colour=DEFAULT_ACCENT)
        container.add_item(ui.TextDisplay(_truncate_text(preview)))
        container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        # Mode multi-select
        mode_select = ui.Select(
            placeholder="Modes (empty = Any Mode)",
            min_values=0,
            max_values=len(MODES),
            options=[
                discord.SelectOption(label=MODE_LABELS[m], value=m, default=m in self.modes)
                for m in MODES
            ],
        )

        async def _on_mode(interaction: discord.Interaction) -> None:
            self.modes = list(mode_select.values)
            self.rebuild()
            await interaction.response.edit_message(view=self)

        mode_select.callback = _on_mode
        container.add_item(ui.ActionRow(mode_select))

        # Tier multi-select
        tier_select = ui.Select(
            placeholder="Tiers (empty = Any Tier)",
            min_values=0,
            max_values=len(TIERS),
            options=[
                discord.SelectOption(label=t, value=t, default=t in self.tiers)
                for t in TIERS
            ],
        )

        async def _on_tier(interaction: discord.Interaction) -> None:
            self.tiers = list(tier_select.values)
            self.rebuild()
            await interaction.response.edit_message(view=self)

        tier_select.callback = _on_tier
        container.add_item(ui.ActionRow(tier_select))

        # Include missions multi-select
        mission_select = ui.Select(
            placeholder="Include Missions (empty = Any Mission)",
            min_values=0,
            max_values=len(MISSION_TYPES),
            options=[
                discord.SelectOption(label=m, value=m, default=m in self.missions)
                for m in MISSION_TYPES
            ],
        )

        async def _on_mission(interaction: discord.Interaction) -> None:
            self.missions = list(mission_select.values)
            self.rebuild()
            await interaction.response.edit_message(view=self)

        mission_select.callback = _on_mission
        container.add_item(ui.ActionRow(mission_select))

        # Exclude missions multi-select
        exclude_select = ui.Select(
            placeholder="Exclude Missions (optional)",
            min_values=0,
            max_values=len(MISSION_TYPES),
            options=[
                discord.SelectOption(label=f"Exclude: {m}"[:100], value=m, default=m in self.exclude_missions)
                for m in MISSION_TYPES
            ],
        )

        async def _on_exclude(interaction: discord.Interaction) -> None:
            self.exclude_missions = list(exclude_select.values)
            self.rebuild()
            await interaction.response.edit_message(view=self)

        exclude_select.callback = _on_exclude
        container.add_item(ui.ActionRow(exclude_select))

        async def _open_details(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(RuleDetailsModal(self))

        async def _quick_fast(interaction: discord.Interaction) -> None:
            self.missions = sorted(FAST_MISSIONS)
            self.rebuild()
            await interaction.response.edit_message(view=self)

        async def _quick_endless(interaction: discord.Interaction) -> None:
            self.missions = sorted(ENDLESS_MISSIONS)
            self.rebuild()
            await interaction.response.edit_message(view=self)

        async def _save(interaction: discord.Interaction) -> None:
            from .dashboard import FissureDashboardView

            settings = await self.cog.get_or_create_user(interaction.user.id)
            had_rules = bool(settings.rules)
            max_rules = await self.cog.config.max_rules_per_user()
            saved = self.build_rule()
            if self.existing_id is None:
                if len(settings.rules) >= max_rules:
                    await interaction.response.send_message(
                        f"You already have the maximum of {max_rules} rules.",
                        ephemeral=True,
                    )
                    return
                settings.rules.append(saved)
            else:
                replaced = False
                for idx, r in enumerate(settings.rules):
                    if r.id == self.existing_id:
                        settings.rules[idx] = saved
                        replaced = True
                        break
                if not replaced:
                    settings.rules.append(saved)
            await self.cog.save_user(settings)
            self.stop()
            dashboard = FissureDashboardView(
                self.cog,
                self.author_id,
                self.guild_id,
                settings=settings,
                selected_rule_id=saved.id,
            )
            dashboard.message = interaction.message
            await interaction.response.edit_message(view=dashboard)
            if self.existing_id is None and not had_rules:
                await self.cog.maybe_auto_test_dm(interaction)

        async def _back(interaction: discord.Interaction) -> None:
            from .dashboard import FissureDashboardView

            settings = await self.cog.get_or_create_user(interaction.user.id)
            self.stop()
            dashboard = FissureDashboardView(
                self.cog,
                self.author_id,
                self.guild_id,
                settings=settings,
                selected_rule_id=self.existing_id,
            )
            dashboard.message = interaction.message
            await interaction.response.edit_message(view=dashboard)

        container.add_item(
            ui.ActionRow(
                _make_button("Name / Node / Timer", _open_details, style=discord.ButtonStyle.secondary),
                _make_button("Fast", _quick_fast, style=discord.ButtonStyle.secondary),
                _make_button("Endless", _quick_endless, style=discord.ButtonStyle.secondary),
                _make_button("Save Rule", _save, style=discord.ButtonStyle.success),
                _make_button("Back", _back, style=discord.ButtonStyle.secondary),
            )
        )
        self.add_item(container)
