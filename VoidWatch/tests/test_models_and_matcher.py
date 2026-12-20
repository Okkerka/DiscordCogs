"""Tests for AlertRule, QuietHours, VW1 share codes, and inverted-index RuleMatcher."""

from __future__ import annotations

import base64
import time
import zlib
from datetime import datetime, timezone

import pytest

from VoidWatch.core.matcher import RuleMatcher
from VoidWatch.core.models import (
    AlertRule,
    Fissure,
    QuietHours,
    UserSettings,
    decode_rules_code,
    encode_rules_code,
    parse_hhmm,
    parse_offset_string,
)


def _make_fissure(
    fid: str = "f1",
    *,
    mode: str = "steel_path",
    tier: str = "Omnia",
    mission: str = "Void Cascade",
    node: str = "Tuvul Commons",
    planet: str = "Zariman",
    remaining_min: int = 60,
    now_ts: float | None = None,
) -> Fissure:
    now = time.time() if now_ts is None else now_ts
    return Fissure(
        id=fid,
        node=node,
        planet=planet,
        mission_type=mission,
        tier=tier,
        enemy="Corpus",
        mode=mode,
        expiry_ts=int(now + remaining_min * 60),
    )


def test_rule_matching_filters_and_excludes():
    now = 1_700_000_000.0
    rule = AlertRule(
        id="r1",
        name="SP Axi Non-Slow",
        modes=("steel_path",),
        tiers=("Axi",),
        missions=(),
        exclude_missions=("Defense", "Interception"),
        locations=("Apollo", "Lua"),
        min_remaining_minutes=15,
    )
    assert rule.matches_fissure(
        _make_fissure("a", mode="steel_path", tier="Axi", mission="Disruption", node="Apollo", planet="Lua", now_ts=now),
        now_ts=now,
    )
    # Excluded mission
    assert not rule.matches_fissure(
        _make_fissure("b", mode="steel_path", tier="Axi", mission="Defense", node="Stöfler", planet="Lua", now_ts=now),
        now_ts=now,
    )
    # Wrong location
    assert not rule.matches_fissure(
        _make_fissure("c", mode="steel_path", tier="Axi", mission="Disruption", node="Kelpie", planet="Sedna", now_ts=now),
        now_ts=now,
    )
    # Too little time left
    assert not rule.matches_fissure(
        _make_fissure("d", mode="steel_path", tier="Axi", mission="Disruption", node="Apollo", planet="Lua", remaining_min=10, now_ts=now),
        now_ts=now,
    )


def test_quiet_hours_midnight_wrap():
    qh = QuietHours(enabled=True, start_hour=23, start_minute=0, end_hour=7, end_minute=0, utc_offset_minutes=60)
    # 22:30 UTC == 23:30 UTC+1 -> quiet
    ts_quiet_late = datetime(2026, 5, 1, 22, 30, tzinfo=timezone.utc).timestamp()
    assert qh.is_quiet(ts_quiet_late)
    # 05:59 UTC == 06:59 UTC+1 -> quiet
    ts_quiet_early = datetime(2026, 5, 1, 5, 59, tzinfo=timezone.utc).timestamp()
    assert qh.is_quiet(ts_quiet_early)
    # 06:00 UTC == 07:00 UTC+1 -> active
    ts_active = datetime(2026, 5, 1, 6, 0, tzinfo=timezone.utc).timestamp()
    assert not qh.is_quiet(ts_active)
    assert parse_offset_string("+05:30") == 330
    assert parse_offset_string("-5") == -300
    assert parse_hhmm("07:30") == (7, 30)


def test_share_code_roundtrip_and_safety():
    rules = [
        AlertRule(
            id="local1",
            name="SP Omnia Cascade",
            modes=("steel_path",),
            tiers=("Omnia",),
            missions=("Void Cascade", "Alchemy"),
            exclude_missions=("Void Armageddon",),
            locations=("Zariman",),
            min_remaining_minutes=20,
            cooldown_minutes=30,
        )
    ]
    code = encode_rules_code(rules)
    assert code.startswith("VW1:")
    decoded = decode_rules_code(code, max_rules=10)
    assert len(decoded) == 1
    assert decoded[0].id != "local1"  # fresh ID assigned
    assert decoded[0].name == rules[0].name
    assert decoded[0].modes == rules[0].modes
    assert decoded[0].tiers == rules[0].tiers
    assert decoded[0].missions == rules[0].missions
    assert decoded[0].exclude_missions == rules[0].exclude_missions
    assert decoded[0].locations == rules[0].locations
    assert decoded[0].min_remaining_minutes == 20
    assert decoded[0].cooldown_minutes == 30

    # Reject bad prefix / corrupt / oversized decompression bomb
    with pytest.raises(ValueError):
        decode_rules_code("BAD:abc")
    with pytest.raises(ValueError):
        decode_rules_code("VW1:%%%invalid%%%")

    bomb = base64.urlsafe_b64encode(zlib.compress(b"A" * 50_000, level=9)).decode("ascii").rstrip("=")
    with pytest.raises(ValueError):
        decode_rules_code(f"VW1:{bomb}")


def test_matcher_wildcards_dedup_coalescing_snooze_and_cooldown():
    now = 1_700_000_000.0
    matcher = RuleMatcher()

    user1 = UserSettings(
        user_id=101,
        rules=[
            AlertRule(id="r1", name="Any Omnia", modes=(), tiers=("Omnia",), missions=(), cooldown_minutes=45),
            AlertRule(id="r2", name="SP Cascade", modes=("steel_path",), tiers=(), missions=("Void Cascade",)),
            AlertRule(id="r3", name="Disabled Rule", modes=(), tiers=(), missions=(), enabled=False),
        ],
    )
    user2 = UserSettings(
        user_id=102,
        snooze_until=int(now + 600),
        rules=[AlertRule(id="r4", name="Everything", modes=(), tiers=(), missions=())],
    )
    matcher.load_all([user1, user2])
    assert matcher.user_count == 2
    assert matcher.active_rule_count == 3

    f1 = _make_fissure("f1", mode="steel_path", tier="Omnia", mission="Void Cascade", now_ts=now)
    f2 = _make_fissure("f2", mode="normal", tier="Lith", mission="Capture", now_ts=now)
    f3 = _make_fissure("f3", mode="normal", tier="Omnia", mission="Alchemy", node="Cambire", planet="Deimos", now_ts=now)

    batch = matcher.match_batch([f1, f2, f3], now_ts=now)
    # User 2 is snoozed -> excluded
    assert 102 not in batch
    # User 1 gets f1 ONCE with both matching rule names, plus f3 via Any Omnia
    assert len(batch[101]) == 2
    by_id = {m.fissure.id: m for m in batch[101]}
    assert by_id["f1"].rule_names == ("Any Omnia", "SP Cascade")
    assert by_id["f3"].rule_names == ("Any Omnia",)

    # Record cooldown on r1 -> f3 should be suppressed 10m later, while f1 still matches r2
    matcher.record_notified(101, batch[101], now_ts=now)
    later = now + 600
    batch2 = matcher.match_batch([f1, f3], now_ts=later)
    assert [m.fissure.id for m in batch2[101]] == ["f1"]
    assert batch2[101][0].rule_names == ("SP Cascade",)

    # After 46 minutes, cooldown expires
    after_cd = now + 46 * 60
    assert matcher.prune_cooldowns(now_ts=after_cd) == 1


def test_rule_mute_and_missed_while_quiet_recap():
    now = datetime(2026, 5, 1, 23, 30, tzinfo=timezone.utc).timestamp()
    matcher = RuleMatcher()
    u_quiet = UserSettings(
        user_id=201,
        rules=[AlertRule(id="r1", name="Lith Cap", modes=("normal",), tiers=("Lith",), missions=("Capture",))],
        quiet_hours=QuietHours(enabled=True, start_hour=23, start_minute=0, end_hour=7, end_minute=0, utc_offset_minutes=0),
    )
    u_muted = UserSettings(
        user_id=202,
        rules=[AlertRule(id="r2", name="Noisy", modes=("normal",), tiers=("Lith",), missions=("Capture",))],
        rule_mutes={"r2": int(now + 3600)},
    )
    matcher.load_all([u_quiet, u_muted])

    f = _make_fissure("fq", mode="normal", tier="Lith", mission="Capture", now_ts=now)
    deliverable, suppressed = matcher.match_batch_detailed([f], now_ts=now)
    assert deliverable == {}
    # Quiet hours user gets a recap entry; explicitly muted rule does NOT spam recap
    assert 201 in suppressed
    assert suppressed[201][0].reason == "quiet_hours"
    assert suppressed[201][0].fissure.id == "fq"
    assert 202 not in suppressed
