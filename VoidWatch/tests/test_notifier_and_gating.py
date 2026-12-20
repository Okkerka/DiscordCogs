"""Tests for allowed-server/role/channel gating, DM circuit breaker, prune, and user deletion."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from VoidWatch.core.models import AlertRule, UserSettings
from VoidWatch.services.notifier import (
    DISCORD_CANNOT_DM_CODE,
    DMNotifier,
    check_setup_context,
    is_user_eligible,
)
from VoidWatch.ui import build_fissure_dm_view


def _make_forbidden_50007() -> discord.Forbidden:
    resp = SimpleNamespace(status=403, reason="Forbidden")
    return discord.Forbidden(resp, {"code": DISCORD_CANNOT_DM_CODE, "message": "Cannot send messages to this user"})  # type: ignore[arg-type]


def test_allowed_server_role_and_channel_gates(fake_bot):
    member_plain = fake_bot.make_user(1, role_ids=())
    member_role = fake_bot.make_user(2, role_ids=(777,))
    guild_allowed = fake_bot.make_guild(100, members={1: member_plain, 2: member_role})
    guild_other = fake_bot.make_guild(200, members={1: member_plain})

    # Empty allowed guilds blocks everything
    assert not is_user_eligible(fake_bot, 2, {})
    assert check_setup_context(guild_allowed, 50, member_role, {}) is not None

    allowed = {"100": {"required_role_id": 777, "allowed_channel_ids": [50]}}
    # Membership + role gate
    assert not is_user_eligible(fake_bot, 1, allowed)
    assert is_user_eligible(fake_bot, 2, allowed)
    assert not is_user_eligible(fake_bot, 999, allowed)

    # Setup context checks: DM, wrong guild, missing role, wrong channel, allowed
    assert check_setup_context(None, 50, member_role, allowed) is not None
    assert check_setup_context(guild_other, 50, member_plain, allowed) is not None
    assert check_setup_context(guild_allowed, 50, member_plain, allowed) is not None
    assert check_setup_context(guild_allowed, 99, member_role, allowed) is not None
    assert check_setup_context(guild_allowed, 50, member_role, allowed) is None


@pytest.mark.asyncio
async def test_dm_circuit_breaker_auto_pauses_after_two_failures(fake_bot):
    err = _make_forbidden_50007()
    user = fake_bot.make_user(55, send=AsyncMock(side_effect=err))
    fake_bot.make_guild(1, members={55: user})
    allowed = {"1": {"required_role_id": None, "allowed_channel_ids": []}}

    persisted: list[UserSettings] = []

    async def _persist(s: UserSettings) -> None:
        persisted.append(s)

    notifier = DMNotifier(fake_bot, persist_user=_persist)
    settings = UserSettings(user_id=55)

    out1 = await notifier.send_view(settings, build_fissure_dm_view([], is_test=True), allowed_guilds=allowed)
    assert not out1.sent
    assert out1.reason == "dm_closed"
    assert settings.dm_failures == 1
    assert settings.dm_paused is False

    out2 = await notifier.send_view(settings, build_fissure_dm_view([], is_test=True), allowed_guilds=allowed)
    assert not out2.sent
    assert out2.reason == "paused_circuit_breaker"
    assert settings.dm_failures == 2
    assert settings.dm_paused is True
    assert len(persisted) == 2

    # Re-test once DMs open resets dm_paused & dm_failures
    user.send = AsyncMock()
    out3 = await notifier.send_view(
        settings,
        build_fissure_dm_view([], is_test=True),
        allowed_guilds=allowed,
        reset_dm_pause_on_success=True,
    )
    assert out3.sent
    assert settings.dm_failures == 0
    assert settings.dm_paused is False


@pytest.mark.asyncio
async def test_idle_zero_guild_remove_and_red_delete(cog, fake_bot):
    # No servers configured -> idle-zero
    assert not cog._should_poll()

    u1 = fake_bot.make_user(11)
    guild = fake_bot.make_guild(500, members={11: u1})
    await cog._save_allowed_guilds({"500": {"required_role_id": None, "allowed_channel_ids": []}})
    # Server configured, but 0 active rules -> still idle-zero
    assert not cog._should_poll()

    s1 = UserSettings(user_id=11, rules=[AlertRule(id="r1", name="Lith", tiers=("Lith",))])
    await cog.save_user(s1)
    assert cog._should_poll()

    # Bot leaves the only allowed server -> pauses polling cleanly
    fake_bot.guilds_map.pop(500)
    await cog.on_guild_remove(guild)
    assert not cog._should_poll()

    # Restore guild & verify red_delete_data_for_user clears both RAM and Config
    fake_bot.guilds_map[500] = guild
    cog._update_wake_state()
    assert cog._should_poll()

    await cog.red_delete_data_for_user(requester="discord_deleted_user", user_id=11)
    assert cog.matcher.get_user(11) is None
    assert cog.matcher.user_count == 0
    assert not cog._should_poll()
    raw = await cog.config.user_from_id(11).all()
    assert raw["rules"] == []


@pytest.mark.asyncio
async def test_prune_removes_old_ineligible_users_only(cog, fake_bot):
    old_ts = int(time.time()) - 40 * 86400
    recent_ts = int(time.time()) - 5 * 86400
    u_eligible = fake_bot.make_user(1)
    fake_bot.make_guild(10, members={1: u_eligible})
    await cog._save_allowed_guilds({"10": {"required_role_id": None, "allowed_channel_ids": []}})

    await cog.save_user(UserSettings(user_id=1, last_seen_eligible=old_ts))  # still eligible
    await cog.save_user(UserSettings(user_id=2, last_seen_eligible=recent_ts))  # departed recently
    await cog.save_user(UserSettings(user_id=3, last_seen_eligible=old_ts))  # departed 40d ago -> prune

    ctx = SimpleNamespace(send=AsyncMock())
    await cog.vwset_prune.callback(cog, ctx, 30)
    assert cog.matcher.get_user(1) is not None
    assert cog.matcher.get_user(2) is not None
    assert cog.matcher.get_user(3) is None


@pytest.mark.asyncio
async def test_cold_boot_wait_until_ready_and_guild_available_wakes_poller(fake_bot, monkeypatch):
    import asyncio
    from VoidWatch.commands.cog import VoidWatch
    from VoidWatch.services.poller import PollResult
    from VoidWatch.tests.conftest import MemoryConfig

    ready_event = asyncio.Event()
    polled_event = asyncio.Event()

    fake_bot.wait_until_ready = ready_event.wait
    mem_config = MemoryConfig()
    monkeypatch.setattr("VoidWatch.commands.cog.Config.get_conf", lambda *a, **kw: mem_config)

    # Instantiate first so register_global/register_user defaults exist, then pre-seed persisted state
    instance = VoidWatch(fake_bot)
    await mem_config.allowed_guilds.set({"500": {"required_role_id": None, "allowed_channel_ids": []}})
    u1 = fake_bot.make_user(11)
    saved = UserSettings(user_id=11, rules=[AlertRule(id="r1", name="Lith", tiers=("Lith",))])
    await mem_config.user_from_id(11).set(saved.to_config())

    async def _fake_poll(*, force: bool = False):
        polled_event.set()
        return PollResult(fissures=[], not_modified=True, source="test", latency_ms=0.0)

    monkeypatch.setattr(instance.poller, "poll", _fake_poll)

    await instance.cog_load()
    try:
        # Guild cache is still empty & bot is not ready -> must NOT poll yet
        await asyncio.sleep(0.05)
        assert not polled_event.is_set()
        assert not instance._should_poll()

        # Discord finishes connecting, caches guild, fires on_guild_available/on_ready
        guild = fake_bot.make_guild(500, members={11: u1})
        await instance.on_guild_available(guild)
        await instance.on_ready()
        ready_event.set()

        await asyncio.wait_for(polled_event.wait(), timeout=2.0)
        assert instance._should_poll()
    finally:
        await instance.cog_unload()


@pytest.mark.asyncio
async def test_poller_sleeps_during_snooze_and_wakes_on_expiry(cog, fake_bot, monkeypatch):
    import asyncio
    from VoidWatch.services.poller import PollResult

    polled_event = asyncio.Event()
    poll_count = 0

    async def _fake_poll(*, force: bool = False):
        nonlocal poll_count
        poll_count += 1
        polled_event.set()
        return PollResult(fissures=[], not_modified=True, source="test", latency_ms=0.0)

    monkeypatch.setattr(cog.poller, "poll", _fake_poll)

    u1 = fake_bot.make_user(22)
    fake_bot.make_guild(600, members={22: u1})
    await cog._save_allowed_guilds({"600": {"required_role_id": None, "allowed_channel_ids": []}})

    # Only active user is snoozed for 0.15s
    settings = UserSettings(
        user_id=22,
        snooze_until=time.time() + 0.15,  # type: ignore[arg-type]
        rules=[AlertRule(id="r1", name="Any", tiers=("Lith",))],
    )
    await cog.save_user(settings)
    assert not cog._should_poll()
    assert cog.matcher.next_snooze_expiry() is not None

    # No poll while snoozed
    await asyncio.sleep(0.05)
    assert poll_count == 0

    # Automatically wakes and polls once snooze expires
    await asyncio.wait_for(polled_event.wait(), timeout=2.0)
    assert poll_count >= 1


@pytest.mark.asyncio
async def test_custom_server_presets_why_intents_warning_and_auto_test(cog, fake_bot):
    from VoidWatch.core.models import encode_rules_code

    # Simulate disabled members intent
    fake_bot.intents = SimpleNamespace(members=False)
    u1 = fake_bot.make_user(33)
    guild = fake_bot.make_guild(700, name="Clan", members={33: u1})
    ctx_add = SimpleNamespace(guild=guild, send=AsyncMock())
    await cog.vwset_addserver.callback(cog, ctx_add)
    assert "members" in ctx_add.send.call_args.args[0].lower()

    # Add a valid VW1: custom server preset
    code = encode_rules_code([AlertRule(id="p1", name="Clan Cascade", modes=("steel_path",), tiers=("Omnia",), missions=("Void Cascade",))])
    ctx_preset = SimpleNamespace(guild=guild, send=AsyncMock())
    await cog.vwset_preset_add.callback(cog, ctx_preset, "Clan Pack", code, description="SP Omnia")
    assert "clan_pack" in cog._allowed_guilds_cache["700"]["custom_presets"]

    # Debug why command reports eligibility, muted rules, and intents
    settings = UserSettings(user_id=33, rules=[AlertRule(id="r1", name="Lith", tiers=("Lith",))], paused=True)
    await cog.save_user(settings)
    ctx_why = SimpleNamespace(send=AsyncMock())
    await cog.vwset_why.callback(cog, ctx_why, u1)
    why_text = ctx_why.send.call_args.args[0]
    assert "Eligible in allowed server(s): `True`" in why_text
    assert "Paused: `True`" in why_text
    assert "Members intent enabled: `False`" in why_text

    # Auto-test DM triggers once when first_alert_tested is False
    interaction = SimpleNamespace(user=u1, followup=AsyncMock())
    await cog.maybe_auto_test_dm(interaction)
    assert u1.send.await_count == 1
    assert cog.matcher.get_user(33).first_alert_tested is True
    # Calling again is a no-op
    await cog.maybe_auto_test_dm(interaction)
    assert u1.send.await_count == 1

