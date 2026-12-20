"""Tests for dual-source fissure poller, ETag 304 handling, DE fallback, and cold seeding."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from VoidWatch.services.poller import (
    FALLBACK_URL,
    PRIMARY_URL,
    FissurePoller,
    parse_de_worldstate_payload,
    parse_warframestat_payload,
)


class _FakeResponse:
    def __init__(self, status: int, payload: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._payload = payload
        self.headers = headers or {}

    async def json(self, content_type: Any = None) -> Any:
        return self._payload

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeSession:
    def __init__(self, routes: dict[str, list[_FakeResponse]]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.closed = False

    def get(self, url: str, headers: dict[str, str] | None = None) -> _FakeResponse:
        self.calls.append((url, dict(headers or {})))
        queue = self.routes[url]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    async def close(self) -> None:
        self.closed = True


def test_parse_warframestat_and_de_worldstate():
    now = 1_700_000_000.0
    future_iso = "2023-11-14T23:13:20.000Z"  # now + 3600s
    past_iso = "2023-11-14T21:13:20.000Z"    # now - 3600s

    primary_payload = [
        {
            "id": "p1",
            "node": "Tuvul Commons (Zariman)",
            "missionType": "Void Cascade",
            "enemy": "Corpus",
            "tier": "Omnia",
            "isHard": True,
            "isStorm": False,
            "expired": False,
            "active": True,
            "expiry": future_iso,
        },
        {
            "id": "p_expired",
            "node": "Hepit (Void)",
            "missionType": "Capture",
            "tier": "Lith",
            "expired": True,
            "expiry": past_iso,
        },
    ]
    parsed, saw_any = parse_warframestat_payload(primary_payload, now_ts=now)
    assert saw_any is True
    assert len(parsed) == 1
    assert parsed[0].id == "p1"
    assert parsed[0].node == "Tuvul Commons"
    assert parsed[0].planet == "Zariman"
    assert parsed[0].mode == "steel_path"
    assert parsed[0].tier == "Omnia"

    future_ms = str(int((now + 3600) * 1000))
    de_payload = {
        "ActiveMissions": [
            {
                "_id": {"$oid": "de_sp_omnia"},
                "Node": "SolNode310",
                "MissionType": "MT_SURVIVAL",
                "Modifier": "VoidT6",
                "Hard": True,
                "Expiry": {"$date": {"$numberLong": future_ms}},
            }
        ],
        "VoidStorms": [
            {
                "_id": {"$oid": "de_storm"},
                "Node": "CrewBattleNode520",
                "ActiveMissionTier": "VoidT4",
                "Faction": "FC_GRINEER",
                "Expiry": {"$date": {"$numberLong": future_ms}},
            }
        ],
    }
    de_parsed = parse_de_worldstate_payload(de_payload, now_ts=now)
    assert len(de_parsed) == 2
    by_id = {f.id: f for f in de_parsed}
    assert by_id["de_sp_omnia"].node == "Circulus"
    assert by_id["de_sp_omnia"].mission_type == "Conjunction Survival"
    assert by_id["de_sp_omnia"].tier == "Omnia"
    assert by_id["de_sp_omnia"].mode == "steel_path"
    assert by_id["de_storm"].node == "Rya"
    assert by_id["de_storm"].planet == "Veil Proxima"
    assert by_id["de_storm"].mode == "void_storm"
    assert by_id["de_storm"].tier == "Axi"


@pytest.mark.asyncio
async def test_poller_etag_304_and_stale_fallback_to_de():
    now_iso_future = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 3600))
    now_iso_past = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 3600))
    de_ms_future = str(int((time.time() + 3600) * 1000))

    session = _FakeSession(
        {
            PRIMARY_URL: [
                _FakeResponse(
                    200,
                    [
                        {
                            "id": "live1",
                            "node": "Hepit (Void)",
                            "missionType": "Capture",
                            "tier": "Lith",
                            "isHard": False,
                            "isStorm": False,
                            "expiry": now_iso_future,
                        }
                    ],
                    headers={"ETag": '"abc123"'},
                ),
                _FakeResponse(304),
                # Stale response (all expired) triggers automatic fallback to DE worldState
                _FakeResponse(
                    200,
                    [{"id": "old1", "node": "Hepit (Void)", "missionType": "Capture", "tier": "Lith", "expiry": now_iso_past}],
                ),
            ],
            FALLBACK_URL: [
                _FakeResponse(
                    200,
                    {
                        "ActiveMissions": [
                            {
                                "_id": {"$oid": "de_live"},
                                "Node": "SolNode406",
                                "MissionType": "MT_CAPTURE",
                                "Modifier": "VoidT1",
                                "Hard": True,
                                "Expiry": {"$date": {"$numberLong": de_ms_future}},
                            }
                        ],
                        "VoidStorms": [],
                    },
                )
            ],
        }
    )

    poller = FissurePoller(session=session)  # type: ignore[arg-type]
    r1 = await poller.poll()
    assert r1.source == "warframestat"
    assert not r1.not_modified
    assert len(r1.fissures) == 1

    r2 = await poller.poll()
    assert r2.not_modified is True
    assert session.calls[1][1].get("If-None-Match") == '"abc123"'
    assert poller.stats.hits_304 == 1

    r3 = await poller.poll()
    assert r3.source == "de_worldstate"
    assert r3.fissures[0].id == "de_live"
    assert r3.fissures[0].node == "Ukko"
    assert r3.fissures[0].mode == "steel_path"
    assert poller.stats.fallback_ok == 1


@pytest.mark.asyncio
async def test_cold_start_seeding_prevents_dm_storm(cog, fake_bot, monkeypatch):
    from VoidWatch.core.models import AlertRule, Fissure, UserSettings
    from VoidWatch.services.poller import PollResult

    user = fake_bot.make_user(42)
    fake_bot.make_guild(1, members={42: user})
    await cog._save_allowed_guilds({"1": {"required_role_id": None, "allowed_channel_ids": []}})

    # Cancel background loop so this test deterministically drives each poll cycle
    if cog._poll_task is not None:
        cog._poll_task.cancel()
        try:
            await cog._poll_task
        except BaseException:
            pass
        cog._poll_task = None

    settings = UserSettings(
        user_id=42,
        rules=[AlertRule(id="all", name="All", modes=(), tiers=(), missions=())],
    )
    await cog.save_user(settings)

    now = int(time.time())
    f1 = Fissure(id="seed1", node="Hepit", planet="Void", mission_type="Capture", tier="Lith", enemy="Corrupted", mode="normal", expiry_ts=now + 3600)
    f2 = Fissure(id="new2", node="Ukko", planet="Void", mission_type="Capture", tier="Meso", enemy="Corrupted", mode="normal", expiry_ts=now + 3600)

    monkeypatch.setattr(
        cog.poller,
        "poll",
        AsyncMock(
            side_effect=[
                PollResult(fissures=[f1], not_modified=False, source="warframestat", latency_ms=10.0),
                PollResult(fissures=[f1, f2], not_modified=False, source="warframestat", latency_ms=10.0),
            ]
        ),
    )

    # First poll cold-seeds without sending DMs
    await cog.run_poll_cycle()
    assert cog._seeded is True
    assert user.send.await_count == 0

    # Second poll alerts ONLY for f2
    await cog.run_poll_cycle()
    assert user.send.await_count == 1


def test_expiry_aligned_adaptive_sleep():
    from VoidWatch.core.models import Fissure

    now = 1_700_000_000.0
    poller = FissurePoller()
    soon = Fissure(id="s1", node="Hepit", planet="Void", mission_type="Capture", tier="Lith", enemy="Corrupted", mode="normal", expiry_ts=int(now + 10))
    later = Fissure(id="l1", node="Ukko", planet="Void", mission_type="Capture", tier="Meso", enemy="Corrupted", mode="normal", expiry_ts=int(now + 600))

    # Earliest expires in 10s -> target = 25s (+/-10% jitter) instead of 60s
    sleep_soon = poller.compute_sleep_seconds(60, active_fissures=[soon, later], now_ts=now)
    assert 22.0 <= sleep_soon <= 28.0

    # Earliest expires far away -> stays around base interval 60s (+/-10%)
    sleep_normal = poller.compute_sleep_seconds(60, active_fissures=[later], now_ts=now)
    assert 54.0 <= sleep_normal <= 66.0
