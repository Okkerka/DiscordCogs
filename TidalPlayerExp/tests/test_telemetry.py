"""Tests for bounded, secret-safe runtime telemetry and [p]setup stats."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from TidalPlayerExp.playback.ffmpeg import FFmpegSourceFactory
from TidalPlayerExp.playback.models import PlaybackEntry, ResolvedSource, SourceKind, SourceReference
from TidalPlayerExp.playback.session import NativePlaybackSession
from TidalPlayerExp.playback.telemetry import PlaybackTelemetry, _REPORT_CHAR_LIMIT
from TidalPlayerExp.providers.search import search_provider
from TidalPlayerExp.providers.spotify import SpotifyProvider


def test_telemetry_percentiles_outcomes_stuck_and_reset(caplog) -> None:
    clock_now = [100.0]
    tel = PlaybackTelemetry(clock=lambda: clock_now[0])

    # Record 5 samples (10, 20, 30, 40, 50 ms)
    for ms in (10, 20, 30, 40, 50):
        with tel.track("resolve", "tidal", slow_threshold=1.0):
            clock_now[0] += ms / 1000.0

    # Record a slow op and a timeout op -> warning logs + incidents
    with caplog.at_level(logging.WARNING, logger="red.tidalplayerexp.telemetry"):
        with tel.track("resolve", "youtube", slow_threshold=0.5):
            clock_now[0] += 1.25
        with pytest.raises(TimeoutError):
            with tel.track("tidal_api", "search", slow_threshold=5.0):
                clock_now[0] += 2.0
                raise TimeoutError("https://secret.invalid/?token=SECRET123")

    # Secret text must NEVER appear in logs, incidents, or formatted report
    assert "SECRET123" not in caplog.text
    assert "secret.invalid" not in caplog.text
    assert "Telemetry slow/stuck" in caplog.text

    # Error with secret message records only safe exception type name
    with pytest.raises(RuntimeError):
        with tel.track("youtube_metadata", "oembed"):
            raise RuntimeError("Authorization: Bearer TOPSECRET")

    # Cancelled outcome is counted separately and does not pollute latency samples
    with pytest.raises(asyncio.CancelledError):
        with tel.track("resolve", "tidal"):
            clock_now[0] += 0.5
            raise asyncio.CancelledError

    tel.incr("prefetch", "hit", 3)
    tel.incr("prefetch", "miss", 1)
    tel.incr("cache", "search_hit", 4)
    tel.incr("cache", "search_miss", 1)

    summary = {(item["stage"], item["tag"]): item for item in tel.stage_summary()}
    tidal_res = summary[("resolve", "tidal")]
    assert tidal_res["count"] == 6
    assert tidal_res["p50_ms"] == 30.0
    assert tidal_res["max_ms"] == 50.0
    assert summary[("resolve", "youtube")]["slow"] == 1
    assert summary[("tidal_api", "search")]["timeouts"] == 1
    assert summary[("youtube_metadata", "oembed")]["errors"] == 1

    # Active in-flight operation reports stuck=True past threshold
    with tel.track("ffmpeg_prime", "encode", slow_threshold=5.0):
        clock_now[0] += 6.5
        active = tel.active_operations()
        assert len(active) == 1
        assert active[0]["stage"] == "ffmpeg_prime"
        assert active[0]["stuck"] is True
        report = tel.format_report(
            runtime_use={
                "sessions": 1,
                "playing": 1,
                "paused": 0,
                "queued": 3,
                "tidal_slots_in_use": "1/4",
                "caches": {"search": 5},
            }
        )
        assert "STUCK" in report
        assert "prefetch: 3/4 (75%)" in report
        assert "search: 4/5 (80%)" in report
        assert "TOPSECRET" not in report
        assert "SECRET123" not in report
        assert len(report) <= _REPORT_CHAR_LIMIT

    assert tel.active_operations() == []

    tel.reset()
    assert tel.stage_summary() == []
    assert tel.recent_incidents() == []
    assert tel.counters() == {}


def test_telemetry_report_respects_discord_limit_under_max_stages() -> None:
    tel = PlaybackTelemetry()
    for i in range(100):
        with tel.track(f"stage_{i}", f"tag_{i}"):
            pass
    report = tel.format_report()
    assert len(report) <= _REPORT_CHAR_LIMIT
    assert report.startswith("```text\n") and report.endswith("\n```")


@pytest.mark.asyncio
async def test_session_and_tidal_handler_emit_telemetry(cog) -> None:
    tel = cog.telemetry
    tel.reset()

    class _Resolver:
        async def resolve(self, ref):
            return ResolvedSource(f"https://example.com/{ref.identifier}.opus", {}, codec="opus", duration=20)

        async def close(self):
            pass

    class _Audio:
        def read(self):
            return b""

        def is_opus(self):
            return True

        def cleanup(self):
            pass

    class _Factory:
        async def create(self, _resolved):
            return _Audio()

        async def close(self):
            pass

    class _Sink:
        async def track_started(self, _gid, _entry):
            pass

        async def track_failed(self, _gid, _entry, _reason):
            pass

        async def queue_ended(self, _gid, _entry):
            pass

    class _VC:
        def __init__(self):
            self.channel = SimpleNamespace(id=77)
            self.guild = SimpleNamespace(voice_client=self)

        def is_connected(self):
            return True

        def play(self, _source, *, after=None):
            pass

        def stop(self):
            pass

        def pause(self):
            pass

        def resume(self):
            pass

        async def disconnect(self, force=True):
            pass

    entry = PlaybackEntry(
        "e1", SourceReference(SourceKind.YOUTUBE, "vid00000001"), None,
        {
            "title": "Song", "artist": "Artist", "album": None, "duration": 20,
            "quality": "YouTube", "image": None, "share_url": None,
            "audio_resolution": None, "track_id": None,
        },
        1,
    )
    sess = NativePlaybackSession(1, _VC(), _Resolver(), _Factory(), _Sink(), telemetry=tel)
    try:
        await sess.enqueue(entry)
        for _ in range(50):
            if sess._source is not None:
                break
            await asyncio.sleep(0.005)
    finally:
        await sess.close()

    ctrs = tel.counters()
    assert ctrs.get(("prefetch", "miss"), 0) >= 1
    assert ctrs.get(("playback", "started"), 0) == 1
    stages = {(s["stage"], s["tag"]) for s in tel.stage_summary()}
    assert ("resolve", "youtube") in stages
    assert ("ffmpeg_create", "youtube") in stages
    assert ("track_prepare", "youtube") in stages

    # TidalHandler cache hit/miss and API tracking
    cog.tidal.session = SimpleNamespace(search=lambda q, models=None: {"tracks": [SimpleNamespace(id=1)]})
    await cog.tidal.search("hello world")
    await cog.tidal.search("hello world")
    ctrs = tel.counters()
    assert ctrs.get(("cache", "search_miss"), 0) >= 1
    assert ctrs.get(("cache", "search_hit"), 0) >= 1

    # [p]setup stats and reset
    ctx = SimpleNamespace(send=AsyncMock())
    await cog.tidalsetup_stats(ctx)
    sent = ctx.send.await_args.args[0]
    assert "TidalPlayerExp Stats" in sent
    assert len(sent) <= _REPORT_CHAR_LIMIT

    ctx.send.reset_mock()
    await cog.tidalsetup_stats(ctx, action="reset")
    assert "reset" in ctx.send.await_args.args[0].lower()
    assert tel.stage_summary() == []


def test_telemetry_histograms_timeline_events_loop_lag_and_health_flags() -> None:
    clock_now = [1000.0]
    wall_now = [1_700_000_000.0]
    tel = PlaybackTelemetry(clock=lambda: clock_now[0], wall_clock=lambda: wall_now[0])

    for ms in (10, 80, 300, 1500, 6000):
        tel.observe("tidal_api", "search", ms / 1000.0, slow_threshold=5.0)
    tel.observe("tidal_api", "search", 10.0, outcome="timeout", detail="TimeoutError", slow_threshold=5.0)
    tel.observe("command", "play", 0.25)
    tel.incr("playback", "started", 2)
    tel.incr("playback", "failed", 1)
    tel.incr("prefetch", "hit", 1)
    tel.incr("prefetch", "miss", 5)
    tel.incr("cache", "coalesce_hit", 3)
    tel.incr("cache", "coalesce_miss", 1)

    tel.record_event("voice", "connected", detail="https://secret.invalid/?token=LEAK99")
    tel.record_loop_lag(0.02)
    tel.record_loop_lag(0.15)
    tel.record_loop_lag(0.65)

    stages = {(s["stage"], s["tag"]): s for s in tel.stage_summary()}
    search = stages[("tidal_api", "search")]
    assert search["min_ms"] == 10.0
    assert search["p50_ms"] > 0
    assert search["p90_ms"] >= search["p50_ms"]
    assert search["p95_ms"] >= search["p90_ms"]
    assert search["p99_ms"] >= search["p95_ms"]
    assert search["max_ms"] == 10000.0
    assert search["timeouts"] == 1
    assert search["last_error_type"] == "TimeoutError"
    assert search["histogram"]["<=50ms"] == 1
    assert search["histogram"]["<=100ms"] == 1
    assert search["histogram"]["<=500ms"] == 1
    assert search["histogram"]["<=2s"] == 1
    assert search["histogram"]["<=10s"] == 2

    rates = tel.hit_rates()
    assert rates["coalesce"]["hit_rate_pct"] == 75.0
    assert rates["prefetch"]["hit_rate_pct"] == 16.7

    timeline = tel.timeline_summary()
    assert len(timeline) == 1
    assert timeline[0]["commands"] == 1
    assert timeline[0]["tracks_started"] == 2
    assert timeline[0]["tracks_failed"] == 1
    assert timeline[0]["timeouts"] == 1

    lag = tel.loop_lag_summary()
    assert lag["samples"] == 3
    assert lag["spikes_over_100ms"] == 2
    assert lag["spikes_over_500ms"] == 1

    events = tel.recent_events()
    # One explicit voice event + one automatic event_loop/lag_spike warning event
    assert len(events) == 2
    assert any(ev["category"] == "event_loop" and ev["action"] == "lag_spike" for ev in events)
    voice_ev = next(ev for ev in events if ev["category"] == "voice")
    assert "LEAK99" not in voice_ev["detail"]
    assert "secret.invalid" not in voice_ev["detail"]
    assert len(lag["recent_spikes"]) == 1
    assert lag["recent_spikes"][0]["lag_ms"] == 650.0
    assert lag["recent_spikes"][0]["active_tidal_ops"] == []

    with tel.track("resolve", "youtube", slow_threshold=1.0):
        clock_now[0] += 2.0
        flags = tel.compute_health_flags(
            runtime_use={
                "ffmpeg_last_failure": "prime_timeout (exit=-1)",
                "retired_sessions": 2,
            },
            diagnostics=["DAVE: 0.2.1 (incompatible with discord.py 2.7.1)"],
            sessions=[{"session_index": 1, "voice_latency_ms": 310.0}],
        )
        codes = {f["code"] for f in flags}
        assert {
            "stuck_operation",
            "dependency_issue",
            "stage_timeouts",
            "high_error_rate",
            "high_latency_p95",
            "event_loop_lag",
            "ffmpeg_last_failure",
            "retired_sessions",
            "high_voice_latency",
            "low_prefetch_hit_rate",
        } <= codes

        filename, raw, payload = tel.export_json(
            runtime_use={"ffmpeg_last_failure": "prime_timeout (exit=-1)", "retired_sessions": 2},
            diagnostics=["DAVE: 0.2.1 (incompatible with discord.py 2.7.1)"],
            sessions=[{"session_index": 1, "voice_latency_ms": 310.0}],
        )
        assert filename.startswith("tidalplayerexp-analytics-") and filename.endswith(".json")
        decoded = json.loads(raw.decode("utf-8"))
        assert decoded["schema_version"] == 1
        assert decoded["health_flags"] == payload["health_flags"]
        assert "LEAK99" not in raw.decode("utf-8")

    tel.reset()
    assert tel.recent_events() == []
    assert tel.timeline_summary() == []
    assert tel.loop_lag_summary()["samples"] == 0


@pytest.mark.asyncio
async def test_setup_stats_export_attaches_sanitized_json_file(cog, monkeypatch) -> None:
    tel = cog.telemetry
    tel.reset()
    tel.observe("resolve", "tidal", 0.12)
    tel.record_event("playback", "track_started", detail="tidal")
    tel.record_loop_lag(0.015)

    async def fake_diagnostics(*_args, **_kwargs):
        return "Python: 3.11.18\nDAVE: 0.1.7 (ready)"

    import TidalPlayerExp.admin_commands as admin_mod
    import TidalPlayerExp.playback.diagnostics as diag_mod

    class _FileStub:
        def __init__(self, fp, filename=None):
            self.fp = fp
            self.filename = filename

    monkeypatch.setattr(admin_mod.discord, "File", _FileStub, raising=False)
    monkeypatch.setattr(diag_mod, "collect_diagnostics", fake_diagnostics)

    ctx = SimpleNamespace(send=AsyncMock(), interaction=None)
    await cog.tidalsetup_stats(ctx, action="export")

    ctx.send.assert_awaited_once()
    kwargs = ctx.send.await_args.kwargs
    sent_file = kwargs["file"]
    assert sent_file.filename.startswith("tidalplayerexp-analytics-")
    assert sent_file.filename.endswith(".json")
    raw = sent_file.fp.read()
    data = json.loads(raw.decode("utf-8"))
    for key in (
        "schema_version",
        "generated_at_utc",
        "uptime_seconds",
        "health_flags",
        "diagnostics",
        "runtime",
        "loop_lag",
        "sessions",
        "active_operations",
        "hit_rates",
        "stages",
        "counters",
        "timeline_minutes",
        "recent_incidents",
        "recent_events",
    ):
        assert key in data
    assert "Python: 3.11.18" in data["diagnostics"]
    assert "process" in data["runtime"]
    assert data["loop_lag"]["samples"] == 1


@pytest.mark.asyncio
async def test_cog_command_error_with_none_self_does_not_fail(cog) -> None:
    ctx = SimpleNamespace(command=SimpleNamespace(name="play"), send=AsyncMock())
    await type(cog).cog_command_error(None, ctx, RuntimeError("boom"))
    ctx.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_cog_load_and_unload_manage_loop_lag_task(cog, monkeypatch) -> None:
    import sys
    from unittest.mock import MagicMock

    module = sys.modules[type(cog).__module__]
    monkeypatch.setattr(module, "initialize_voice_runtime", lambda: None)
    monkeypatch.setattr(module, "PlayerControllerView", MagicMock())
    cog._migrate_config = AsyncMock()
    cog.tokens.restore = AsyncMock(return_value=None)
    cog.bot.wait_until_ready = asyncio.Event().wait

    try:
        await cog.cog_load()
        assert cog._loop_lag_task is not None
        assert not cog._loop_lag_task.done()
        assert cog._loop_lag_task not in cog._tasks
    finally:
        await cog.cog_unload()
    assert cog._loop_lag_task is None


@pytest.mark.asyncio
async def test_new_provider_and_ffmpeg_telemetry_hooks(cog) -> None:
    tel = cog.telemetry
    tel.reset()

    # FFmpegSourceFactory._record_failure
    factory = FFmpegSourceFactory(telemetry=tel)
    factory._record_failure("prime_timeout (exit=-1)")
    assert tel.counters().get(("ffmpeg_failure", "prime_timeout")) == 1
    assert any(ev["category"] == "ffmpeg" and ev["action"] == "prime_timeout" for ev in tel.recent_events())

    # TidalHandler._coalesce hit/miss
    gate = asyncio.Event()

    async def slow_op():
        await gate.wait()
        return "ok"

    t1 = asyncio.create_task(cog.tidal._coalesce("track", "t1", slow_op))
    await asyncio.sleep(0)
    t2 = asyncio.create_task(cog.tidal._coalesce("track", "t1", slow_op))
    await asyncio.sleep(0)
    gate.set()
    assert await asyncio.gather(t1, t2) == ["ok", "ok"]
    assert tel.counters().get(("cache", "coalesce_miss")) == 1
    assert tel.counters().get(("cache", "coalesce_hit")) == 1

    # search_provider timing
    class _Worker:
        _telemetry = tel

        async def resolve_dependency_root(self):
            return None

        def common_args(self, _a, _b):
            return []

        async def run_child(self, _args, *, deadline, ceiling):
            return b""

    assert await search_provider(_Worker(), "hello", "youtube") is None
    assert any(s["stage"] == "provider_search" and s["tag"] == "youtube" for s in tel.stage_summary())

    # SpotifyProvider timing
    async def run_blocking(fn, timeout=10.0):
        return fn()

    sp = SpotifyProvider(
        bot=SimpleNamespace(get_shared_api_tokens=AsyncMock(return_value={})),
        run_blocking=run_blocking,
        is_closing=lambda: False,
        retry_cooldown=10.0,
        max_items=100,
        login_ttl=60.0,
        login_error_cls=RuntimeError,
        get_runtime=lambda: {"available": False},
        telemetry=tel,
    )
    sp.client = object()
    assert await sp.run(lambda _c: {"ok": True}, timeout=5.0) == {"ok": True}
    assert any(s["stage"] == "spotify_api" and s["tag"] == "call" for s in tel.stage_summary())


@pytest.mark.asyncio
async def test_duration_reads_mapping_proxy_and_rec_search_skips_search_miss(cog) -> None:
    # 1. PlaybackEntry.meta is a MappingProxyType, not a plain dict.
    entry = PlaybackEntry(
        "e_dur", SourceReference(SourceKind.TIDAL, "123"), None,
        {
            "title": "Track", "artist": "Artist", "album": None, "duration": 215,
            "quality": "LOSSLESS", "image": None, "share_url": None,
            "audio_resolution": None, "track_id": 123,
        },
        1,
    )
    fake_snap = SimpleNamespace(
        current=entry,
        paused=False,
        queued=(),
        position=12.3,
        repeat="off",
    )
    fake_vc = SimpleNamespace(is_connected=lambda: True, average_latency=0.04)
    fake_session = SimpleNamespace(
        snapshot=lambda: fake_snap,
        voice_client=fake_vc,
        _prefetched=None,
        _prefetch_task=None,
        _retained_tasks=(),
    )
    cog.backend._sessions = {42: fake_session}
    _, sessions_info = cog._collect_telemetry_context()
    assert len(sessions_info) == 1
    assert sessions_info[0]["duration_s"] == 215

    # 2. rec_search foreground peek must not inflate cache.search_miss.
    tel = cog.telemetry
    tel.reset()
    cog.tidal._cache.clear()
    cog.tidal.session = SimpleNamespace(search=lambda q, models=None: {"tracks": [SimpleNamespace(id=7)]})
    await cog.tidal.search("artist song", cache_category="rec_search")
    ctrs = tel.counters()
    assert ctrs.get(("cache", "search_miss"), 0) == 0
    assert ctrs.get(("cache", "rec_search_miss"), 0) == 1

    # When already in foreground search cache, rec_search reuses it as a search_hit.
    await cog.tidal.search("shared query", cache_category="search")
    await cog.tidal.search("shared query", cache_category="rec_search")
    ctrs = tel.counters()
    assert ctrs.get(("cache", "search_miss"), 0) == 1
    assert ctrs.get(("cache", "search_hit"), 0) == 1


@pytest.mark.asyncio
async def test_lastfm_telemetry_captures_api_and_http_errors(cog, monkeypatch) -> None:
    tel = cog.telemetry
    tel.reset()
    cog._lastfm_api_key = "dummy-test-key"
    cog._lastfm_key_loaded = True
    cog._lastfm_similar_cache.clear()

    class _FakeResp:
        def __init__(self, payload=None, raise_exc=None):
            self._payload = payload
            self._raise_exc = raise_exc

        async def __aenter__(self):
            if self._raise_exc is not None:
                raise self._raise_exc
            return self

        async def __aexit__(self, *_args):
            return False

        def raise_for_status(self):
            return None

        async def json(self, content_type=None):
            return self._payload

    responses = [
        _FakeResp(payload={"error": 6, "message": "Track not found"}),
        _FakeResp(raise_exc=RuntimeError("boom")),
    ]

    class _FakeSession:
        closed = False

        def get(self, *_args, **_kwargs):
            return responses.pop(0)

    monkeypatch.setattr(cog, "_get_http_session", lambda: _FakeSession())

    assert await cog._lastfm_similar_tracks("Artist", "Song") == []
    assert await cog._lastfm_similar_tracks("Artist", "Song2") == []

    ctrs = tel.counters()
    assert ctrs.get(("lastfm", "api_error")) == 1
    assert ctrs.get(("lastfm", "http_error")) == 1
    events = tel.recent_events()
    assert any(ev["category"] == "lastfm" and ev["action"] == "api_error" and ev["detail"] == "code_6" for ev in events)
    assert any(ev["category"] == "lastfm" and ev["action"] == "http_error" and ev["detail"] == "RuntimeError" for ev in events)
    assert any(s["stage"] == "lastfm_api" and s["tag"] == "similar" for s in tel.stage_summary())


def test_loop_lag_spike_captures_active_ops_and_resets() -> None:
    clock_now = [10.0]
    wall_now = [1_700_000_000.0]
    tel = PlaybackTelemetry(clock=lambda: clock_now[0], wall_clock=lambda: wall_now[0])

    with tel.track("resolve", "tidal", slow_threshold=5.0):
        tel.record_loop_lag(1.25)

    lag = tel.loop_lag_summary()
    assert len(lag["recent_spikes"]) == 1
    spike = lag["recent_spikes"][0]
    assert spike["lag_ms"] == 1250.0
    assert spike["active_tidal_ops"] == ["resolve/tidal"]
    assert "occurred_at_utc" in spike
    assert isinstance(spike["asyncio_tasks"], int)

    flags = tel.compute_health_flags()
    lag_flag = next(f for f in flags if f["code"] == "event_loop_lag")
    assert "active_tidal_ops=1" in lag_flag["message"]
    assert spike["occurred_at_utc"] in lag_flag["message"]

    tel.reset()
    assert tel.loop_lag_summary()["recent_spikes"] == []
    assert tel.recent_events() == []
