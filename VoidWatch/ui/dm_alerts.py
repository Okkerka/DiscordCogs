"""Zero-RAM persistent DM alert layouts and DynamicItem quick-action buttons."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import ui

from ..core.matcher import MatchedFissure
from ..core.models import ExtraAlertEvent
from ..core.worldstate_data import TIER_COLORS
from .base import DEFAULT_ACCENT, MAX_COMPONENTS_TEXT_CHARS, _truncate_text

if TYPE_CHECKING:
    from ..commands.cog import VoidWatch


class FissureSnoozeButton(
    ui.DynamicItem[ui.Button],
    template=r"vw:snooze:(?P<mins>\d+)",
):
    """Stateless DM snooze button. Uses 0 bytes of ViewStore memory per sent DM."""

    def __init__(self, mins: int) -> None:
        self.mins = mins
        label = f"Snooze {mins // 60}h" if mins >= 60 and mins % 60 == 0 else f"Snooze {mins}m"
        super().__init__(
            ui.Button(
                label=label,
                style=discord.ButtonStyle.secondary,
                custom_id=f"vw:snooze:{mins}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Item[Any],
        match: Any,
    ) -> "FissureSnoozeButton":
        return cls(int(match.group("mins")))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog: VoidWatch | None = interaction.client.get_cog("VoidWatch")  # type: ignore[assignment]
        if cog is None or cog._closed:
            await interaction.response.send_message(
                "VoidWatch is currently unavailable.",
                ephemeral=True,
            )
            return
        until_ts = await cog.snooze_user(interaction.user.id, self.mins)
        await interaction.response.send_message(
            f"Warframe DMs snoozed until <t:{until_ts}:t> (<t:{until_ts}:R>). "
            "Use `/voidwatch settings` inside an allowed server to manage or resume early.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class FissurePauseButton(
    ui.DynamicItem[ui.Button],
    template=r"vw:pause",
):
    """Stateless DM pause-all button. Uses 0 bytes of ViewStore memory per sent DM."""

    def __init__(self) -> None:
        super().__init__(
            ui.Button(
                label="Pause All",
                style=discord.ButtonStyle.danger,
                custom_id="vw:pause",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Item[Any],
        match: Any,
    ) -> "FissurePauseButton":
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        cog: VoidWatch | None = interaction.client.get_cog("VoidWatch")  # type: ignore[assignment]
        if cog is None or cog._closed:
            await interaction.response.send_message(
                "VoidWatch is currently unavailable.",
                ephemeral=True,
            )
            return
        await cog.set_user_paused(interaction.user.id, True)
        await interaction.response.send_message(
            "All Warframe DM alerts are now **paused**. "
            "Run `/voidwatch settings` inside an allowed server to resume.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class FissureMuteRuleButton(
    ui.DynamicItem[ui.Button],
    template=r"vw:muterule:(?P<rule_id>[A-Za-z0-9_-]{1,32}):(?P<mins>\d+)",
):
    """Stateless per-rule quick mute button (0 bytes of ViewStore memory per DM)."""

    def __init__(self, rule_id: str, mins: int = 120) -> None:
        self.rule_id = rule_id
        self.mins = mins
        label = f"Mute Rule {mins // 60}h" if mins >= 60 and mins % 60 == 0 else f"Mute {mins}m"
        super().__init__(
            ui.Button(
                label=label,
                style=discord.ButtonStyle.secondary,
                custom_id=f"vw:muterule:{rule_id}:{mins}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Item[Any],
        match: Any,
    ) -> "FissureMuteRuleButton":
        return cls(str(match.group("rule_id")), int(match.group("mins")))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog: VoidWatch | None = interaction.client.get_cog("VoidWatch")  # type: ignore[assignment]
        if cog is None or cog._closed:
            await interaction.response.send_message(
                "VoidWatch is currently unavailable.",
                ephemeral=True,
            )
            return
        until_ts, rule_name = await cog.mute_user_rule(interaction.user.id, self.rule_id, self.mins)
        if rule_name is None:
            await interaction.response.send_message(
                "That rule no longer exists.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Muted rule **{rule_name}** until <t:{until_ts}:t> (<t:{until_ts}:R>). "
            "Your other rules remain active.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def _format_fissure_detailed(matched: MatchedFissure) -> str:
    f = matched.fissure
    rules = ", ".join(matched.rule_names)
    return (
        f"**[{f.mode_label}] {f.tier} — {f.mission_type}**\n"
        f"{f.location_display} • {f.enemy} • Ends <t:{f.expiry_ts}:R> (<t:{f.expiry_ts}:t>)\n"
        f"-# Rules: {rules}"
    )


def _format_fissure_compact(matched: MatchedFissure) -> str:
    f = matched.fissure
    rules = ", ".join(matched.rule_names)
    return (
        f"**{f.mode_short} {f.tier} {f.mission_type}** — {f.location_display} • "
        f"<t:{f.expiry_ts}:R> *(rules: {rules})*"
    )


def build_fissure_dm_view(
    matches: list[MatchedFissure],
    *,
    style: str = "detailed",
    is_test: bool = False,
) -> ui.LayoutView:
    """Build a Components V2 DM alert view containing ONLY DynamicItem buttons."""
    view = ui.LayoutView(timeout=None)
    accent = DEFAULT_ACCENT
    if matches:
        accent = TIER_COLORS.get(matches[0].fissure.tier, DEFAULT_ACCENT)

    container = ui.Container(accent_colour=accent)
    if is_test:
        header = "### VoidWatch — Test DM\nDMs are working! Your alerts will arrive in this format."
    elif len(matches) == 1:
        header = "### New Void Fissure Match"
    else:
        header = f"### {len(matches)} New Void Fissure Matches"

    lines: list[str] = []
    budget = MAX_COMPONENTS_TEXT_CHARS - len(header) - 120
    used = 0
    omitted = 0
    formatter = _format_fissure_compact if style == "compact" else _format_fissure_detailed
    separator = "\n" if style == "compact" else "\n\n"

    unique_rule_ids: set[str] = set()
    for matched in matches:
        if not is_test:
            unique_rule_ids.update(matched.rule_ids)
        block = formatter(matched)
        block_cost = len(block) + len(separator)
        if lines and used + block_cost > budget:
            omitted += 1
            continue
        lines.append(block)
        used += block_cost

    if omitted:
        lines.append(f"-# …and {omitted} more matching fissure(s). Run `/voidwatch now` in an allowed server.")

    body = separator.join(lines) if lines else "-# Sample test alert (no matching active fissures specified)."
    container.add_item(ui.TextDisplay(_truncate_text(header)))
    container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    container.add_item(ui.TextDisplay(_truncate_text(body, limit=budget + 100)))
    container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

    buttons: list[ui.Item[Any]] = [
        FissureSnoozeButton(60),
        FissureSnoozeButton(240),
    ]
    # Add zero-RAM per-rule quick mute when exactly one real rule triggered this DM
    if not is_test and len(unique_rule_ids) == 1:
        only_rule_id = next(iter(unique_rule_ids))
        if only_rule_id.isalnum():
            buttons.append(FissureMuteRuleButton(only_rule_id, 120))
    buttons.append(FissurePauseButton())

    container.add_item(ui.ActionRow(*buttons))
    view.add_item(container)
    return view


def build_extra_alert_dm_view(
    events: list[ExtraAlertEvent],
    *,
    style: str = "detailed",
) -> ui.LayoutView:
    """Build a Components V2 DM alert view for non-fissure alerts (DynamicItem-only)."""
    view = ui.LayoutView(timeout=None)
    accent = events[0].accent_color if events else DEFAULT_ACCENT
    container = ui.Container(accent_colour=accent)

    header = "### VoidWatch World Alert" if len(events) == 1 else f"### {len(events)} VoidWatch World Alerts"
    budget = MAX_COMPONENTS_TEXT_CHARS - len(header) - 120
    blocks: list[str] = []
    used = 0
    for ev in events:
        if style == "compact":
            one_line = ev.body.replace("\n", " • ")
            block = f"**{ev.title}** — {one_line}"
        else:
            block = f"**{ev.title}**\n{ev.body}"
        cost = len(block) + 2
        if blocks and used + cost > budget:
            break
        blocks.append(block)
        used += cost

    body = "\n\n".join(blocks) if blocks else "-# No alert details."
    container.add_item(ui.TextDisplay(_truncate_text(header)))
    container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    container.add_item(ui.TextDisplay(_truncate_text(body, limit=budget + 100)))
    container.add_item(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    container.add_item(
        ui.ActionRow(
            FissureSnoozeButton(60),
            FissureSnoozeButton(240),
            FissurePauseButton(),
        )
    )
    view.add_item(container)
    return view
