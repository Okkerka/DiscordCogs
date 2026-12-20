"""Tests for cog setup, real discord.py Components V2 payloads, DynamicItems, and UI checks."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord import ui

from VoidWatch import setup
from VoidWatch.core.matcher import MatchedFissure
from VoidWatch.core.models import AlertRule, Fissure, UserSettings
from VoidWatch.ui import (
    ActiveFissuresView,
    ExtrasSettingsView,
    FissureDashboardView,
    FissureMuteRuleButton,
    FissurePauseButton,
    FissureSnoozeButton,
    MissedRecapView,
    RuleEditorView,
    _count_components,
    _total_text_chars,
    build_extra_alert_dm_view,
    build_fissure_dm_view,
)


@pytest.mark.asyncio
async def test_setup_registers_cog_and_dynamic_items(fake_bot, monkeypatch):
    from VoidWatch.tests.conftest import MemoryConfig

    monkeypatch.setattr("VoidWatch.commands.cog.Config.get_conf", lambda *a, **kw: MemoryConfig())
    await setup(fake_bot)
    instance = fake_bot.get_cog("VoidWatch")
    assert instance is not None
    # Verify commands collected from UserCommandsMixin and AdminCommandsMixin
    top_cmds = {cmd.name: cmd for cmd in instance.get_commands()}
    assert "voidwatch" in top_cmds
    assert top_cmds["voidwatch"].fallback == "settings"
    assert {c.name for c in top_cmds["voidwatch"].commands} == {"now", "arbi", "reset"}
    assert "vwset" in top_cmds
    assert {c.name for c in top_cmds["vwset"].commands} == {
        "addserver",
        "removeserver",
        "servers",
        "role",
        "channel",
        "preset",
        "why",
        "interval",
        "maxrules",
        "status",
        "poll",
        "prune",
        "testmatch",
    }
    preset_cmd = next(c for c in top_cmds["vwset"].commands if c.name == "preset")
    assert {c.name for c in preset_cmd.commands} == {"add", "remove", "list"}
    await instance.cog_load()
    assert FissureSnoozeButton in fake_bot.dynamic_items
    assert FissurePauseButton in fake_bot.dynamic_items
    assert FissureMuteRuleButton in fake_bot.dynamic_items
    await instance.cog_unload()
    assert FissureSnoozeButton not in fake_bot.dynamic_items
    assert FissurePauseButton not in fake_bot.dynamic_items
    assert FissureMuteRuleButton not in fake_bot.dynamic_items


def test_dm_view_components_v2_limits_and_zero_ram_viewstore():
    now = int(time.time())
    matches = [
        MatchedFissure(
            fissure=Fissure(
                id=f"f{i}",
                node=f"Node {i}",
                planet="Void",
                mission_type="Void Cascade",
                tier="Omnia",
                enemy="Corrupted",
                mode="steel_path",
                expiry_ts=now + 3600 + i * 60,
            ),
            rule_names=("SP Omnia Meta",),
            rule_ids=("r1",),
        )
        for i in range(40)  # intentionally large batch to test truncation
    ]

    for style in ("detailed", "compact"):
        view = build_fissure_dm_view(matches, style=style)
        assert isinstance(view, ui.LayoutView)
        assert _count_components(view) <= 40
        assert _total_text_chars(view) <= 4000
        payload = view.to_components()
        assert isinstance(payload, list) and payload

        # Confirm zero per-message RAM storage in real discord.py ViewStore
        store = discord.ui.view.ViewStore(state=SimpleNamespace())
        store.add_view(view, message_id=123456789)
        assert store._views == {}
        assert store._synced_message_views == {}
        assert len(store._dynamic_items) == 3  # Snooze, MuteRule, Pause


def test_extra_alert_dm_view_zero_ram_viewstore():
    from VoidWatch.core.models import ExtraAlertEvent

    ev = ExtraAlertEvent(
        kind="arbitration",
        key="arbi:test",
        title="[S-Tier] Arbitration — Interception",
        body="**Callisto (Jupiter)** • Est. 13.3–16.7 VE/min",
        accent_color=0xF1C40F,
        expiry_ts=int(time.time()) + 3600,
    )
    view = build_extra_alert_dm_view([ev], style="detailed")
    assert _count_components(view) <= 40
    assert _total_text_chars(view) <= 4000
    assert view.to_components()
    store = discord.ui.view.ViewStore(state=SimpleNamespace())
    store.add_view(view, message_id=987654321)
    assert store._views == {}
    assert store._synced_message_views == {}
    assert len(store._dynamic_items) == 2


@pytest.mark.asyncio
async def test_dynamic_item_snooze_and_pause_callbacks(cog, fake_bot):
    snooze_btn = FissureSnoozeButton(60)
    interaction = SimpleNamespace(
        client=fake_bot,
        user=SimpleNamespace(id=77),
        response=AsyncMock(),
    )
    await snooze_btn.callback(interaction)
    settings = cog.matcher.get_user(77)
    assert settings is not None
    assert settings.snooze_until > time.time() + 3500
    assert interaction.response.send_message.await_count == 1

    pause_btn = FissurePauseButton()
    await pause_btn.callback(interaction)
    assert cog.matcher.get_user(77).paused is True

    # Per-rule quick mute DynamicItem
    settings.rules = [AlertRule(id="deadbeef", name="Noisy Lith", tiers=("Lith",))]
    await cog.save_user(settings)
    mute_btn = FissureMuteRuleButton("deadbeef", 120)
    await mute_btn.callback(interaction)
    assert cog.matcher.get_user(77).is_rule_muted("deadbeef") is True


@pytest.mark.asyncio
async def test_dashboard_editor_and_browser_payloads_and_interaction_check(cog, fake_bot):
    u1 = fake_bot.make_user(10)
    u2 = fake_bot.make_user(20)
    guild = fake_bot.make_guild(1, members={10: u1, 20: u2})
    await cog._save_allowed_guilds({"1": {"required_role_id": None, "allowed_channel_ids": []}})

    s1 = UserSettings(
        user_id=10,
        rules=[AlertRule(id="r1", name="Fast", modes=("normal",), tiers=("Lith",), missions=("Capture",))],
    )
    await cog.save_user(s1)

    for tab in ("fissures", "arbitrations", "world", "settings"):
        dash = FissureDashboardView(cog, author_id=10, guild_id=1, settings=s1, initial_tab=tab)
        assert _count_components(dash) <= 40
        assert _total_text_chars(dash) <= 4000
        assert dash.to_components()
        dash.stop()

    dash = FissureDashboardView(cog, author_id=10, guild_id=1, settings=s1, initial_tab="fissures")

    editor = RuleEditorView(cog, author_id=10, guild_id=1, existing_rule=s1.rules[0])
    assert _count_components(editor) <= 40
    assert _total_text_chars(editor) <= 4000
    assert editor.to_components()

    browser = ActiveFissuresView(cog, author_id=10, guild_id=1, from_dashboard=True)
    assert _count_components(browser) <= 40
    assert _total_text_chars(browser) <= 4000
    assert browser.to_components()

    extras_view = ExtrasSettingsView(cog, author_id=10, guild_id=1, settings=s1)
    assert _count_components(extras_view) <= 40
    assert _total_text_chars(extras_view) <= 4000
    assert extras_view.to_components()

    recap_view = MissedRecapView(cog, author_id=10, guild_id=1)
    assert _count_components(recap_view) <= 40
    assert _total_text_chars(recap_view) <= 4000
    assert recap_view.to_components()

    # Different user rejected by interaction_check
    other_interaction = SimpleNamespace(
        guild=guild,
        guild_id=1,
        channel_id=100,
        user=u2,
        response=AsyncMock(),
    )
    assert await dash.interaction_check(other_interaction) is False

    # Same user in allowed guild accepted
    ok_interaction = SimpleNamespace(
        guild=guild,
        guild_id=1,
        channel_id=100,
        user=u1,
        response=AsyncMock(),
    )
    assert await dash.interaction_check(ok_interaction) is True
    dash.stop()
    editor.stop()
    browser.stop()
    extras_view.stop()
    recap_view.stop()


@pytest.mark.asyncio
async def test_voidwatch_command_reloads_persisted_settings(cog, fake_bot):
    from VoidWatch.core.models import ArbitrationPrefs, ExtraAlertPrefs

    u1 = fake_bot.make_user(44)
    guild = fake_bot.make_guild(1, members={44: u1})
    await cog._save_allowed_guilds({"1": {"required_role_id": None, "allowed_channel_ids": [], "custom_presets": {}}})

    original = UserSettings(
        user_id=44,
        rules=[AlertRule(id="r99", name="SP Omnia", modes=("steel_path",), tiers=("Omnia",))],
        extras=ExtraAlertPrefs(arbitration=ArbitrationPrefs(enabled=True, tiers=("S",), min_ve_per_min=12.0)),
    )
    await cog.save_user(original)
    # Simulate stale/cold RAM cache while persisted Config still holds user's setup
    cog.matcher.clear()
    assert cog.matcher.get_user(44) is None

    sent_views = []

    async def _send(*args, **kwargs):
        sent_views.append(kwargs.get("view"))
        return SimpleNamespace(id=1)

    ctx = SimpleNamespace(
        guild=guild,
        channel=SimpleNamespace(id=10),
        author=u1,
        interaction=None,
        send=_send,
    )
    await cog.voidwatch.callback(cog, ctx)
    reloaded = cog.matcher.get_user(44)
    assert reloaded is not None
    assert [r.name for r in reloaded.rules] == ["SP Omnia"]
    assert reloaded.extras.arbitration.enabled is True
    assert reloaded.extras.arbitration.min_ve_per_min == 12.0
    assert sent_views and isinstance(sent_views[0], FissureDashboardView)
    assert [r.name for r in sent_views[0].settings.rules] == ["SP Omnia"]
    sent_views[0].stop()


@pytest.mark.asyncio
async def test_arbitration_tier_buttons_auto_enable_and_disable(cog, fake_bot):
    u1 = fake_bot.make_user(50)
    guild = fake_bot.make_guild(1, members={50: u1})
    await cog._save_allowed_guilds({"1": {"required_role_id": None, "allowed_channel_ids": [], "custom_presets": {}}})
    s = UserSettings(user_id=50)
    await cog.save_user(s)

    dash = FissureDashboardView(cog, author_id=50, guild_id=1, settings=s, initial_tab="arbitrations")
    interaction = SimpleNamespace(
        guild=guild,
        guild_id=1,
        channel_id=10,
        user=u1,
        response=AsyncMock(),
    )
    # Starting from OFF, clicking B enables ONLY B (no surprise extra tiers)
    await dash.toggle_arbi_tiers(interaction, ("B",))
    updated = cog.matcher.get_user(50)
    assert updated is not None
    assert updated.extras.arbitration.enabled is True
    assert updated.extras.arbitration.tiers == ("B",)

    # Clicking S adds S in canonical order
    await dash.toggle_arbi_tiers(interaction, ("S",))
    updated = cog.matcher.get_user(50)
    assert updated is not None
    assert updated.extras.arbitration.tiers == ("S", "B")

    # Toggling all off auto-disables alerts
    await dash.toggle_arbi_tiers(interaction, ("S", "B"))
    updated = cog.matcher.get_user(50)
    assert updated is not None
    assert updated.extras.arbitration.enabled is False
    assert updated.extras.arbitration.tiers == ()
    dash.stop()
