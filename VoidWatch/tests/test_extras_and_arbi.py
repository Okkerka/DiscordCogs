"""Tests for Arbitrations (arbi.guide + browse.wf), Invasions, Baro, and Cycles."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from VoidWatch.core.matcher import RuleMatcher
from VoidWatch.core.models import (
    ArbitrationPrefs,
    BaroPrefs,
    CyclePrefs,
    ExtraAlertPrefs,
    InvasionPrefs,
    UserSettings,
)
from VoidWatch.services.extras_poller import (
    build_extra_events,
    merge_arbi_metadata,
    parse_arbi_guide_html,
    parse_arby_tiers_js,
    parse_arbys_txt,
    parse_baro_payload,
    parse_cycle_payload,
    parse_invasions_payload,
    parse_warframestat_arbitration,
)


def test_parse_arby_tiers_js_and_arbi_guide_html():
    js_sample = """
    window.arbyTiers = {
        SolNode25: "S",
        SolNode147: "A",
        SolNode149: "B",
    };
    """
    tiers = parse_arby_tiers_js(js_sample)
    assert tiers == {"SolNode25": "S", "SolNode147": "A", "SolNode149": "B"}

    html_sample = """
    <div>
      <p>Callisto, Sinai, Io</p>
      <p>Difficulty: Callisto:Hard, Sinai/Io: Very Hard</p>
      <p>Callisto expected VE 800-1000, Sinai/Io expected VE 400-500.</p>
      <p>Casta, Seimeni, Cinxia</p>
      <p>Difficulty: Easy</p>
      <p>Expected VE on Cinxia 600-800, Expected VE on Casta or Seimeni is 450-550.</p>
    </div>
    """
    guide = parse_arbi_guide_html(html_sample)
    assert guide["callisto"]["ve_hr_min"] == 800
    assert guide["callisto"]["ve_hr_max"] == 1000
    assert guide["cinxia"]["ve_hr_min"] == 600
    assert guide["cinxia"]["ve_hr_max"] == 800
    assert guide["casta"]["ve_hr_min"] == 450
    assert guide["seimeni"]["ve_hr_max"] == 550

    merged = merge_arbi_metadata(tiers, guide)
    assert merged["SolNode25"].tier == "S"
    assert round(merged["SolNode25"].ve_min_high, 1) == 16.7


def test_parse_arbys_txt_and_fallback_with_ve_per_min():
    now = 1_750_000_000
    txt = "\n".join(
        [
            f"{now - 7200},SolNode130",   # expired
            f"{now - 600},SolNode25",     # active: Callisto (S, 800-1000 VE/hr = 13.3-16.7/min)
            f"{now + 3000},SolNode147",   # upcoming: Cinxia (A, 600-800 VE/hr = 10.0-13.3/min)
            f"{now + 6600},SolNode9999",  # unknown -> F-tier fallback
        ]
    )
    current, upcoming = parse_arbys_txt(txt, now_ts=now)
    assert current is not None
    assert current.node == "Callisto"
    assert current.tier == "S"
    assert round(current.ve_min_low, 1) == 13.3
    assert round(current.ve_min_high, 1) == 16.7
    assert len(upcoming) == 2
    assert upcoming[0].node == "Cinxia"
    assert upcoming[0].tier == "A"
    assert upcoming[1].tier == "F"

    # Fallback warframestat parser maps known node by display name
    fb = parse_warframestat_arbitration(
        {
            "node": "Tyana Pass (Mars)",
            "type": "Mirror Defense",
            "enemy": "Corpus",
            "expiry": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now + 1800)),
        },
        now_ts=now,
    )
    assert fb is not None
    assert fb.tier == "S"
    assert fb.ve_hr_max == 1000


def test_extras_matching_arbi_invasions_baro_and_cycles():
    now = time.time()
    arbi, _ = parse_arbys_txt(f"{int(now - 60)},SolNode25", now_ts=now)
    invasions = parse_invasions_payload(
        [
            {
                "id": "inv1",
                "node": "Ceres (Gabii)",
                "completed": False,
                "completion": 42.5,
                "attacker": {"reward": {"asString": "Orokin Catalyst Blueprint"}},
                "defender": {"reward": {"asString": "Mutalist Alad V Nav Coordinate"}},
            },
            {
                "id": "inv_done",
                "node": "Earth (Lith)",
                "completed": True,
                "attacker": {"reward": {"asString": "Forma Blueprint"}},
            },
        ],
        now_ts=now,
    )
    assert {i.reward_category for i in invasions} == {"catalyst", "mutalist_nav"}

    baro = parse_baro_payload(
        {
            "id": "baro1",
            "location": "Larunda Relay (Mercury)",
            "active": True,
            "activation": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - 3600)),
            "expiry": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now + 3600)),  # leaves in 1h
            "inventory": [{"item": "Primed Flow"}, {"item": "Primed Continuity"}],
        }
    )
    cetus = parse_cycle_payload(
        "cetus",
        {
            "id": "cetus1",
            "state": "day",
            "expiry": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now + 240)),  # 4m until night
        },
        now_ts=now,
    )
    duviri = parse_cycle_payload(
        "duviri",
        {
            "id": "duv1",
            "state": "sorrow",
            "expiry": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now + 3600)),
        },
        now_ts=now,
    )

    events = build_extra_events(
        arbitration=arbi,
        invasions=invasions,
        baro=baro,
        cycles={"cetus": cetus, "duviri": duviri},
        now_ts=now,
    )

    matcher = RuleMatcher()
    u_match = UserSettings(
        user_id=1,
        extras=ExtraAlertPrefs(
            arbitration=ArbitrationPrefs(enabled=True, tiers=("S",), min_ve_per_min=15.0),
            invasions=InvasionPrefs(enabled=True, rewards=("catalyst",)),
            baro=BaroPrefs(enabled=True, before_departure_hours=2),
            cycles=CyclePrefs(enabled=True, cetus_night=True, cetus_night_lead_minutes=5, duviri_states=("sorrow",)),
        ),
    )
    u_skip_arbi = UserSettings(
        user_id=2,
        extras=ExtraAlertPrefs(
            arbitration=ArbitrationPrefs(enabled=True, tiers=("S",), min_ve_per_min=20.0),
        ),
    )
    matcher.load_all([u_match, u_skip_arbi])
    assert matcher.needed_extra_sources(now_ts=now) == {"arbitration", "invasions", "baro", "cetus", "duviri"}

    matched = matcher.match_extra_events(events, now_ts=now)
    assert 2 not in matched
    kinds_u1 = {ev.kind for ev in matched[1]}
    assert kinds_u1 == {"arbitration", "invasion", "baro_arrive", "baro_depart", "cycle"}
    assert sum(1 for ev in matched[1] if ev.kind == "invasion") == 1
    assert sum(1 for ev in matched[1] if ev.kind == "cycle") == 2


@pytest.mark.asyncio
async def test_extras_cold_seed_and_dedup(cog, fake_bot, monkeypatch):
    user = fake_bot.make_user(88)
    fake_bot.make_guild(1, members={88: user})
    await cog._save_allowed_guilds({"1": {"required_role_id": None, "allowed_channel_ids": [], "custom_presets": {}}})

    # Cancel background loop so this test deterministically drives each extras cycle
    if cog._poll_task is not None:
        cog._poll_task.cancel()
        try:
            await cog._poll_task
        except BaseException:
            pass
        cog._poll_task = None

    await cog.update_user_extras(
        88,
        arbitration=ArbitrationPrefs(enabled=True, tiers=("S", "A"), min_ve_per_min=10.0),
    )

    now = time.time()
    arbi1, _ = parse_arbys_txt(f"{int(now - 60)},SolNode25", now_ts=now)
    arbi2, _ = parse_arbys_txt(f"{int(now - 30)},SolNode147", now_ts=now)
    ev1 = build_extra_events(arbitration=arbi1, invasions=[], baro=None, cycles={}, now_ts=now)
    ev2 = build_extra_events(arbitration=arbi2, invasions=[], baro=None, cycles={}, now_ts=now)

    monkeypatch.setattr(cog.extras_poller, "poll_needed", AsyncMock(side_effect=[ev1, ev1, ev2]))

    # Cold-seed sends 0 DMs
    await cog.run_extras_cycle()
    assert cog._extras_seeded is True
    assert user.send.await_count == 0

    # Same event stays deduplicated
    await cog.run_extras_cycle()
    assert user.send.await_count == 0

    # New A-tier Cinxia alerts once
    await cog.run_extras_cycle()
    assert user.send.await_count == 1
