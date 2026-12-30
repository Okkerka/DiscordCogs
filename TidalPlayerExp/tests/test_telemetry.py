"""Tests for bounded, secret-safe runtime telemetry and [p]setup stats."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from TidalPlayerExp.playback.models import PlaybackEntry, ResolvedSource, SourceKind, SourceReference
from TidalPlayerExp.playback.session import NativePlaybackSession
from TidalPlayerExp.playback.telemetry import PlaybackTelemetry, _REPORT_CHAR_LIMIT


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
