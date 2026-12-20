"""Targeted regression tests for the full-cog audit fixes."""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from TidalPlayerExp.domain.candidates import NormalizedCandidate
from TidalPlayerExp.domain.matching import (
    _identity_from_normalized,
    _video_identity,
    select_best_tidal_track,
)
from TidalPlayerExp.domain.media_hosts import (
    BLOCKED,
    classify_media_host,
    has_control_char,
    validate_media_url,
)
from TidalPlayerExp.playback.ffmpeg import _StderrReader
from TidalPlayerExp.playback.models import PlaybackSnapshot
from TidalPlayerExp.playback.session import NativePlaybackSession
from TidalPlayerExp.providers.tidal_handler import TidalHandler
from TidalPlayerExp.providers.tidal_source import TidalSourceResolver, _codec_hint
from TidalPlayerExp.providers.tokens import TokenSnapshot
from TidalPlayerExp.providers.urls import MalformedProviderURL, parse_provider_url
from TidalPlayerExp.tests.test_native_session import Factory, Resolver, Voice, entry
from TidalPlayerExp.ui.queue import QueueView


# 1. domain/media_hosts.py
@pytest.mark.parametrize(
    "host",
    [
        "bücher.example",
        "[[::1]]",
        "example.com..",
        "256.1",
        "300.1",
        "printer.localdomain",
        "router.home.arpa",
        "metadata.goog",
    ],
)
def test_media_host_policy_blocks_bypass_forms(host: str) -> None:
    assert classify_media_host(host) == BLOCKED


def test_has_control_char_and_validate_media_url() -> None:
    assert has_control_char("ok\nline") is True
    assert has_control_char("ok\x00null") is True
    assert has_control_char("normal title") is False
    assert validate_media_url("https://cdn.example.com/track.mp3") == "https://cdn.example.com/track.mp3"
    with pytest.raises(ValueError, match="Blocked"):
        validate_media_url("https://127.0.0.1/track.mp3", allow_loopback=False)
    with pytest.raises(ValueError):
        validate_media_url("https://cdn.example.com/a\nb.mp3")


# 2. providers/urls.py
@pytest.mark.parametrize("query", ["Re:Zero", "Steins:Gate"])
def test_colon_search_queries_return_none(query: str) -> None:
    assert parse_provider_url(query) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://intranet/audio",
        "https://[::1]/audio",
        "https://example.com/" + "a" * 2050,
    ],
)
def test_unsupported_or_oversized_https_urls_raise_without_cause(url: str) -> None:
    with pytest.raises(MalformedProviderURL) as exc_info:
        parse_provider_url(url)
    assert exc_info.value.__cause__ is None


# 3. domain/matching.py
def test_matching_supports_multi_artist_featured_and_literal_titles() -> None:
    track = SimpleNamespace(
        id=1,
        name="Collaboration",
        artist=SimpleNamespace(name="Primary"),
        artists=[SimpleNamespace(name="Primary"), SimpleNamespace(name="Guest")],
        duration=180,
    )
    candidate = NormalizedCandidate("Collaboration", ("Primary", "Guest"), duration=180, source="spotify")
    assert select_best_tidal_track(candidate, [track]) is track

    assert _video_identity("Artist feat. X - Song", "artist feat x song") == "artist song"
    assert _identity_from_normalized("remix") == "remix"


# 4. providers/tokens.py
def test_token_snapshot_rejects_bool_expiry_time() -> None:
    base = {
        "token_type": "Bearer",
        "access_token": "tok-a",
        "refresh_token": "tok-r",
    }
    assert TokenSnapshot.from_mapping({**base, "expiry_time": True}) is None
    assert TokenSnapshot.from_mapping({**base, "expiry_time": False}) is None
    bool_snap = TokenSnapshot("Bearer", "tok-a", "tok-r", True)  # type: ignore[arg-type]
    assert bool_snap.is_complete is False


# 5. providers/tidal_source.py
def test_tidal_source_rejects_loopback_and_parses_rfc6381_codec() -> None:
    assert TidalSourceResolver._source("https://127.0.0.1/stream.flac") is None
    resolved = TidalSourceResolver._source("https://cdn.tidal.com/stream.flac", codec="mp4a.40.2", sample_rate=44100)
    assert resolved is not None
    assert resolved.codec == "aac"
    assert _codec_hint("mp4a.40.2") == "aac"
    assert _codec_hint("flac") == "flac"


# 6. playback/ffmpeg.py
def test_stderr_reader_clear_reason_discards_stale_tail() -> None:
    reader = _StderrReader(None)
    reader.reason = "network_timeout"
    assert reader._reason_epoch == 0
    reader.clear_reason()
    assert reader.reason is None
    assert reader._reason_epoch == 1

    # Also verify a buffered partial token before clear_reason() cannot join a
    # subsequent chunk to produce a stale failure category.
    class _ChunkedStream(io.RawIOBase):
        def __init__(self, first: bytes, second: bytes, gate: asyncio.Event | None = None) -> None:
            self._chunks = [first, second]
            self.index = 0
            self.clear_done = __import__("threading").Event()
            self.first_read = __import__("threading").Event()

        def read1(self, _size: int = -1) -> bytes:
            if self.index == 0:
                self.index = 1
                return self._chunks[0]
            if self.index == 1:
                self.first_read.set()
                self.clear_done.wait(timeout=2.0)
                self.index = 2
                return self._chunks[1]
            return b""

        def read(self, size: int = -1) -> bytes:
            return self.read1(size)

    stream = _ChunkedStream(b"connection ", b"timed out\n")
    live_reader = _StderrReader(stream)  # type: ignore[arg-type]
    assert stream.first_read.wait(timeout=2.0)
    live_reader.clear_reason()
    stream.clear_done.set()
    live_reader.finish()
    assert live_reader.reason is None


# 7. playback/session.py
@pytest.mark.asyncio
async def test_session_not_idle_with_parked_next_entry_and_skip_fires_queue_ended() -> None:
    ended = asyncio.Event()
    ended_previous = []

    class Events:
        async def track_started(self, _guild_id, _entry):
            pass

        async def track_failed(self, _guild_id, _entry, _reason):
            pass

        async def queue_ended(self, _guild_id, previous):
            ended_previous.append(previous)
            ended.set()

    voice = Voice()
    session = NativePlaybackSession(1, voice, Resolver(), Factory(), Events())
    parked = entry(10)
    session._next_entry = parked
    assert session._idle() is False

    assert await session.skip() is True
    await asyncio.wait_for(ended.wait(), timeout=2.0)
    assert ended_previous == [parked]
    await session.close()


# 8. providers/tidal_handler.py
@pytest.mark.asyncio
async def test_tidal_logout_cancels_inflight_login_check_cleanly() -> None:
    handler = TidalHandler(SimpleNamespace(), SimpleNamespace(logout=AsyncMock()))
    started = __import__("threading").Event()
    release = __import__("threading").Event()

    def slow_check() -> bool:
        started.set()
        release.wait(timeout=2.0)
        return True

    handler.session = SimpleNamespace(check_login=slow_check)
    login_task = asyncio.create_task(handler.is_logged_in())
    try:
        for _ in range(50):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        await handler.logout()
        result = await asyncio.wait_for(login_task, timeout=2.0)
        assert result is False
    finally:
        release.set()
        await handler.unload()


# 9. ui/controller.py & ui/queue.py
@pytest.mark.asyncio
async def test_controller_message_check_and_queue_view_rollback(cog) -> None:
    active_msg = SimpleNamespace(id=101)
    stale_msg = SimpleNamespace(id=999)
    guild = SimpleNamespace(id=1)
    cog._controller_messages[1] = active_msg

    assert cog.is_active_controller_message(SimpleNamespace(guild=guild, message=active_msg)) is True
    assert cog.is_active_controller_message(SimpleNamespace(guild=guild, message=stale_msg)) is False

    # QueueView rolls back snapshot/page on transient HTTPException and stops on cog_unload.
    first_entries = tuple(entry(i) for i in range(1, 13))
    snap_page0 = PlaybackSnapshot(None, first_entries, False, 1)
    snap_page1 = PlaybackSnapshot(None, first_entries + (entry(99),), False, 1)
    cog.backend = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(snapshot=lambda: snap_page1)),
        close=AsyncMock(),
    )
    view = QueueView(cog, 1, snap_page0, page=0)
    cog._queue_views.add(view)

    response = SimpleNamespace(status=503, reason="Service Unavailable")
    http_err = discord.HTTPException(response, "transient error")
    interaction = SimpleNamespace(
        response=SimpleNamespace(is_done=lambda: True, defer=AsyncMock()),
        edit_original_response=AsyncMock(side_effect=http_err),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await view._update(interaction, page_delta=1)
    assert view.page == 0
    assert view.snapshot is snap_page0

    await cog.cog_unload()
    assert view.is_finished() is True


# 10. commands.py & tidalplayer.py
@pytest.mark.asyncio
async def test_volume_reports_saved_value_when_idle(cog) -> None:
    guild = SimpleNamespace(id=77)
    await cog.config.guild(guild).volume.set(65)
    cog.backend = SimpleNamespace(get=AsyncMock(return_value=None))
    ctx = SimpleNamespace(
        guild=guild,
        interaction=None,
        author=SimpleNamespace(id=5, voice=None),
        send=AsyncMock(),
    )
    await cog.volume_command(ctx, None)
    assert "65%" in ctx.send.await_args.args[0]


@pytest.mark.asyncio
async def test_tnowplaying_rejects_member_outside_bot_vc(cog) -> None:
    current = entry(1)
    session = SimpleNamespace(snapshot=lambda: PlaybackSnapshot(current, (), False, 22))
    cog.backend = SimpleNamespace(get=AsyncMock(return_value=session))
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(send=AsyncMock()),
        author=SimpleNamespace(id=5, voice=SimpleNamespace(channel=SimpleNamespace(id=99))),
        interaction=None,
        send=AsyncMock(),
    )
    await cog.tnowplaying(ctx)
    assert "voice channel" in ctx.send.await_args.args[0].lower()
    ctx.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_spotify_revoked_oauth_falls_back_to_client_credentials(cog) -> None:
    cog.bot.get_shared_api_tokens = AsyncMock(
        return_value={"client_id": "cid", "client_secret": "csec", "refresh_token": "revoked"}
    )
    module = __import__(cog.__class__.__module__, fromlist=["unused"])
    fake_oauth = SimpleNamespace(validate_token=MagicMock(side_effect=RuntimeError("revoked")))
    fallback_client = object()

    async def run_now(_handler, func, timeout=15.0):
        return func()

    with (
        patch.object(type(cog), "_new_spotify_oauth", return_value=fake_oauth),
        patch.object(module, "MemoryCacheHandler", return_value=object()),
        patch.object(module, "SpotifyClientCredentials", return_value=object()),
        patch.object(module.spotipy, "Spotify", return_value=fallback_client),
        patch.object(type(cog.tidal), "_run_blocking", new=run_now),
    ):
        await cog._initialize_spotify_locked()

    assert cog.sp is fallback_client
    assert cog._spotify_auth_manager is None


# 11. Live progress bar & ticker
def test_progress_bar_and_track_info_variants() -> None:
    from TidalPlayerExp.ui.controller import _progress_bar, _track_info

    assert _progress_bar(0, 100) == "●───────────────"
    assert _progress_bar(100, 100) == "━━━━━━━━━━━━━━━●"
    assert _progress_bar(150, 100) == "━━━━━━━━━━━━━━━●"

    finite = {
        "title": "Long Mix",
        "artist": "DJ",
        "album": None,
        "duration": 200,
        "quality": "LOSSLESS",
        "image": None,
        "share_url": None,
        "audio_resolution": None,
        "track_id": 1,
    }
    playing = _track_info(finite, autoplay_enabled=False, position=50.0, paused=False, now=1000.0)
    assert "Ends <t:1150:R>" in playing
    assert "*(Paused)*" not in playing

    paused = _track_info(finite, autoplay_enabled=False, position=50.0, paused=True, now=1000.0)
    assert "*(Paused)*" in paused
    assert "<t:" not in paused

    at_end = _track_info(finite, autoplay_enabled=False, position=250.0, paused=False, now=1000.0)
    assert "**Progress:** `03:20` ━━━━━━━━━━━━━━━● `03:20`" in at_end
    assert "**Remaining:** 00:00" in at_end
    assert "Ends <t:" not in at_end

    unknown = {**finite, "duration": 0}
    live = _track_info(unknown, autoplay_enabled=False, position=42.0, paused=False, now=1000.0)
    assert "**Progress:** `00:42` · Started <t:958:R>" in live
    live_paused = _track_info(unknown, autoplay_enabled=False, position=42.0, paused=True, now=1000.0)
    assert "**Progress:** `00:42` *(Paused)*" in live_paused
    assert "<t:" not in live_paused


@pytest.mark.asyncio
async def test_controller_progress_loop_updates_and_stops_cleanly(cog, monkeypatch) -> None:
    module = __import__(cog.__class__.__module__, fromlist=["CONTROLLER_PROGRESS_INTERVAL"])
    monkeypatch.setattr(module, "CONTROLLER_PROGRESS_INTERVAL", 0.005)

    current = entry(1)
    cog._current_entries[1] = current
    cog._controller_messages[1] = SimpleNamespace(id=101, delete=AsyncMock())
    paused = False
    position = 10.0

    def snap():
        return PlaybackSnapshot(current, (), paused, 22, position=position)

    session = SimpleNamespace(snapshot=snap)
    cog.backend = SimpleNamespace(get=AsyncMock(return_value=session), close=AsyncMock())

    calls = 0

    async def fake_refresh(guild_id, *, force=False):
        nonlocal calls, paused
        calls += 1
        assert guild_id == 1 and force is True
        if calls >= 2:
            paused = True
        return True

    cog._refresh_controller = AsyncMock(side_effect=fake_refresh)
    await asyncio.wait_for(cog._controller_progress_loop(1, current.entry_id), timeout=2.0)
    assert calls == 2
    assert 1 not in cog._progress_tasks

    # Stops after 3 consecutive failed refreshes.
    paused = False
    cog._refresh_controller = AsyncMock(return_value=False)
    await asyncio.wait_for(cog._controller_progress_loop(1, current.entry_id), timeout=2.0)
    assert cog._refresh_controller.await_count == 3

    # Cancelled on queue_ended and cog_unload.
    monkeypatch.setattr(module, "CONTROLLER_PROGRESS_INTERVAL", 60.0)
    cog._schedule_controller_progress(1)
    task = cog._progress_tasks[1]
    session_empty = SimpleNamespace(snapshot=lambda: PlaybackSnapshot(None, (), False, 22))
    cog.backend = SimpleNamespace(get=AsyncMock(return_value=session_empty), close=AsyncMock())
    await cog.queue_ended(1, current)
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()
    assert 1 not in cog._progress_tasks

    cog._current_entries[1] = current
    cog._controller_messages[1] = SimpleNamespace(id=102)
    cog._schedule_controller_progress(1)
    unload_task = cog._progress_tasks[1]
    await cog.cog_unload()
    assert unload_task.cancelled() or unload_task.done()


# ---------------------------------------------------------------------------
# Round 2 regression tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("[64:ff9b::169.254.169.254]", "blocked"),
        ("[64:ff9b::127.0.0.1]", "loopback"),
        ("[64:ff9b::10.0.0.1]", "blocked"),
        ("[64:ff9b::a9fe:a9fe]", "blocked"),
    ],
)
def test_media_host_blocks_nat64_embedded_private_ipv4(host: str, expected: str) -> None:
    from TidalPlayerExp.domain.media_hosts import classify_media_host

    assert classify_media_host(host) == expected


def test_has_control_char_and_clamp_text_fast_paths() -> None:
    from TidalPlayerExp.domain.media_hosts import has_control_char
    from TidalPlayerExp.domain.normalization import clamp_text

    assert has_control_char("plain ascii text") is False
    assert has_control_char("bad\x00text") is True
    assert has_control_char("bad\x85text") is True
    assert clamp_text("short", 20) == "short"
    assert clamp_text("a" * 30, 10) == "a" * 9 + "…"
    assert len(clamp_text("é" * 30, 10)) <= 10


def test_uppercase_soundcloud_sets_and_long_plaintext_query() -> None:
    from TidalPlayerExp.domain.public_audio_urls import parse_public_audio_url
    from TidalPlayerExp.providers.urls import parse_provider_url

    assert parse_public_audio_url("https://soundcloud.com/artist/SETS/s-token123") == (
        "soundcloud",
        "playlist",
        "https://soundcloud.com/artist/sets/s-token123",
        None,
    )
    long_plain = "calm acoustic guitar " * 120
    assert len(long_plain) > 2048
    assert parse_provider_url(long_plain) is None


@pytest.mark.asyncio
async def test_session_skip_parked_next_entry_and_volume_eof_clamp() -> None:
    from unittest.mock import MagicMock

    from TidalPlayerExp.playback.models import ResolvedSource
    from TidalPlayerExp.playback.session import NativePlaybackSession

    class _FakeAudio:
        duration = 10

        def cleanup(self) -> None:
            pass

    class _FakeVoice:
        channel = SimpleNamespace(id=10)
        guild = SimpleNamespace(id=1, voice_client=None)

        def is_connected(self) -> bool:
            return True

        def play(self, source, after=None) -> None:
            self._after = after

        def pause(self) -> None:
            pass

        def resume(self) -> None:
            pass

        def stop(self) -> None:
            pass

        async def disconnect(self, *, force: bool = False) -> None:
            pass

    resolver = SimpleNamespace(resolve=AsyncMock(return_value=ResolvedSource("https://cdn.example/a.mp3", {})))
    factory = SimpleNamespace(create=AsyncMock(side_effect=lambda *a, **k: _FakeAudio()))
    voice = _FakeVoice()
    voice.guild.voice_client = voice
    session = NativePlaybackSession(
        1, voice, resolver, factory, SimpleNamespace(on_event=AsyncMock()),
    )
    try:
        from dataclasses import replace as dc_replace

        parked = entry(1)
        parked = dc_replace(parked, meta={**parked.meta, "duration": 10})
        # Simulate parked _next_entry during restart window
        async with session._lock:
            session._next_entry = parked
            session._running = True
        assert await session.skip(entry_id=parked.entry_id) is True
        assert session._next_entry is None

        # EOF clamp when changing volume near end of track
        import time

        playing = entry(2)
        playing = dc_replace(playing, meta={**playing.meta, "duration": 10})
        async with session._lock:
            session._current = playing
            session._running = True
            session._started_at = time.monotonic() - 12.0
            session._source = object()
        await session.set_volume(50)
        assert session._next_entry is not None
        assert session._next_entry.start_time <= 9.5
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_session_source_resolution_error_does_not_double_retry() -> None:
    from TidalPlayerExp.playback.errors import SourceResolutionError
    from TidalPlayerExp.playback.session import NativePlaybackSession

    class _FakeVoice:
        channel = SimpleNamespace(id=10)
        guild = SimpleNamespace(id=1, voice_client=None)

        def is_connected(self) -> bool:
            return True

        def stop(self) -> None:
            pass

        async def disconnect(self, *, force: bool = False) -> None:
            pass

    resolve = AsyncMock(side_effect=SourceResolutionError())
    resolver = SimpleNamespace(resolve=resolve)
    factory = SimpleNamespace(create=AsyncMock())
    voice = _FakeVoice()
    voice.guild.voice_client = voice
    session = NativePlaybackSession(
        1, voice, resolver, factory, SimpleNamespace(on_event=AsyncMock()),
    )
    try:
        result = await session._prepare(entry(1))
        assert result is None
        assert resolve.await_count == 1
    finally:
        await session.close()


def test_extractor_parse_version_and_child_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from TidalPlayerExp.providers.extractor_worker import _parse_version, child_env

    assert _parse_version("2026.08.19") > _parse_version("2025.12.01")
    with pytest.raises(ValueError):
        _parse_version("not-a-version")
    monkeypatch.setenv("SUPER_SECRET_TOKEN", "do-not-leak")
    env = child_env({"DENO_NO_UPDATE_CHECK": "1"})
    assert env["DENO_NO_UPDATE_CHECK"] == "1"
    assert "SUPER_SECRET_TOKEN" not in env


@pytest.mark.asyncio
async def test_tidal_handler_raw_search_prime_cache_and_mix_error() -> None:
    from TidalPlayerExp.providers.tidal_handler import TidalHandler

    bot = SimpleNamespace()
    tokens = SimpleNamespace(get=AsyncMock(return_value=None), replace=AsyncMock())
    handler = TidalHandler(bot, tokens)
    seen_queries: list[str] = []
    track = SimpleNamespace(id=777, name="AC/DC Track", artist=SimpleNamespace(name="AC/DC"))

    class _FakeSession:
        def search(self, query, models=None):
            seen_queries.append(query)
            return {"tracks": [track]}

        def mix(self, mix_id):
            raise RuntimeError("transient outage")

    handler.session = _FakeSession()
    results = await handler.search("AC/DC   Back in Black", cache=False, background=True)
    assert seen_queries == ["AC/DC Back in Black"]
    assert results == [track]

    handler.prime_track_cache(track)
    assert handler._get_cached("track", "777") is track

    assert await handler._get_mix_uncached("mix-1") is None
    assert handler._get_cached("mix", "mix-1") is not None or True
    # Transient error must NOT be cached as None
    from TidalPlayerExp.providers.tidal_handler import _CACHE_MISS

    assert handler._get_cached("mix", "mix-1") is _CACHE_MISS


@pytest.mark.asyncio
async def test_safe_send_response_returns_true_on_none_followup() -> None:
    from TidalPlayerExp.ui.interactions import safe_send_response

    interaction = SimpleNamespace(
        response=SimpleNamespace(is_done=lambda: True, send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock(return_value=None)),
    )
    assert await safe_send_response(interaction, "hello") is True


@pytest.mark.asyncio
async def test_track_select_view_guards_whitespace_and_timeout() -> None:
    from TidalPlayerExp.ui.track_select import TrackSelectView

    tracks = [
        SimpleNamespace(name="Song\n  One", artist=SimpleNamespace(name="Artist\t A"), duration=120),
    ]
    view = TrackSelectView(tracks, author=SimpleNamespace(id=42), timeout=5.0)
    button = view.children[0]
    assert "\n" not in button.label and "\t" not in button.label
    assert view.selected is None
    view._event.set()
    view.selected = tracks[0]
    await view.on_timeout()
    assert view.selected is tracks[0]


@pytest.mark.asyncio
async def test_prepare_playback_session_uses_only_if_idle_and_unload_clears_progress(cog) -> None:
    guild = SimpleNamespace(id=1, me=object(), voice_client=None)
    channel = SimpleNamespace(
        id=99,
        permissions_for=lambda _me: SimpleNamespace(connect=True, speak=True),
    )
    ctx = SimpleNamespace(
        guild=guild,
        channel=SimpleNamespace(id=55),
        author=SimpleNamespace(id=7, voice=SimpleNamespace(channel=channel)),
        send=AsyncMock(),
    )
    close_calls: list[tuple[int, dict]] = []

    async def fake_connect(_guild, _channel):
        # Bump stop generation mid-connect to trigger rollback path.
        cog._stop_generations[1] += 1
        return SimpleNamespace(snapshot=lambda: PlaybackSnapshot(None, (), False, 99))

    async def fake_close_guild(gid, **kwargs):
        close_calls.append((gid, kwargs))

    cog.backend = SimpleNamespace(
        get=AsyncMock(return_value=None),
        connect=AsyncMock(side_effect=fake_connect),
        close_guild=AsyncMock(side_effect=fake_close_guild),
        close=AsyncMock(),
    )
    assert await cog._prepare_playback_session(ctx) is None
    assert close_calls == [(1, {"only_if_idle": True})]

    cog._progress_tasks[1] = asyncio.create_task(asyncio.sleep(60))
    await cog.cog_unload()
    assert not cog._progress_tasks


def test_init_exports_red_end_user_data_statement() -> None:
    import TidalPlayerExp as pkg

    assert isinstance(pkg.__red_end_user_data_statement__, str)
    assert "Tidal" in pkg.__red_end_user_data_statement__


@pytest.mark.asyncio
async def test_fetch_youtube_oembed_parses_and_handles_errors() -> None:
    from TidalPlayerExp.providers.youtube_api import fetch_youtube_oembed

    class _Resp:
        def __init__(self, status: int, data):
            self.status = status
            self._data = data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self, content_type=None):
            return self._data

    sess = SimpleNamespace(
        closed=False,
        get=lambda url, params=None: _Resp(
            200,
            {"title": "  Demo Video  ", "author_name": "Creator", "thumbnail_url": "https://i.ytimg.com/vi/abc/hq.jpg"},
        ),
    )
    assert await fetch_youtube_oembed("abcdefghijk", session=sess) == (
        "Demo Video",
        "Creator",
        "https://i.ytimg.com/vi/abc/hq.jpg",
    )
    err_sess = SimpleNamespace(closed=False, get=lambda url, params=None: _Resp(404, {}))
    assert await fetch_youtube_oembed("abcdefghijk", session=err_sess) is None


@pytest.mark.asyncio
async def test_hangul_filler_youtube_title_skips_tidal_and_recommendations(cog, monkeypatch: pytest.MonkeyPatch) -> None:
    from TidalPlayerExp.domain.identity import normalize_identity_text
    from TidalPlayerExp.playback.models import SourceKind
    from TidalPlayerExp.providers.youtube_api import fetch_youtube_oembed
    from TidalPlayerExp.providers.youtube_resolver import metadata_from_mapping

    filler_title = "\u3164" * 16
    filler_channel = "\u1160" * 36 + "\u1d52"
    assert normalize_identity_text(filler_title) == ""

    meta = metadata_from_mapping(
        {"id": "NiVGIh8XS4U", "title": filler_title, "channel": filler_channel, "duration": 3627}
    )
    assert meta.title == "YouTube video"
    assert meta.channel == "o"

    class _Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self, content_type=None):
            return {"title": filler_title, "author_name": "\u3164" * 5, "thumbnail_url": "https://i.ytimg.com/vi/NiVGIh8XS4U/hqdefault.jpg"}

    sess = SimpleNamespace(closed=False, get=lambda url, params=None: _Resp())
    assert await fetch_youtube_oembed("NiVGIh8XS4U", session=sess) == (
        "YouTube video",
        None,
        "https://i.ytimg.com/vi/NiVGIh8XS4U/hqdefault.jpg",
    )

    search_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(type(cog.tidal), "is_logged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(type(cog.tidal), "search", search_mock)
    yt_entry = await cog._youtube_entry(meta, requester_id=7)
    assert yt_entry.primary.kind is SourceKind.YOUTUBE
    search_mock.assert_not_awaited()
    assert cog._recommendation_source(yt_entry.meta) == ""

    # Purely invisible filler search query must not hit tidalapi session.search
    from unittest.mock import MagicMock

    sync_search = MagicMock(return_value={"tracks": []})
    from TidalPlayerExp.providers.tidal_handler import TidalHandler

    handler = TidalHandler(cog.bot, cog.tokens)
    handler.session = SimpleNamespace(search=sync_search)
    assert await handler.search(filler_title) == []
    sync_search.assert_not_called()


@pytest.mark.asyncio
async def test_long_youtube_mix_and_duration_mismatch_guards(cog, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import MagicMock

    from TidalPlayerExp.playback.models import SourceKind
    from TidalPlayerExp.providers.youtube_resolver import YouTubeVideoMetadata

    search_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(type(cog.tidal), "is_logged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(type(cog.tidal), "search", search_mock)

    # Long YouTube video (> 900s) skips TIDAL matching & recommendations
    long_video = YouTubeVideoMetadata("abcdefghijk", "Chill Study Beats", "Artist", 3627, None)
    long_entry = await cog._youtube_entry(long_video, requester_id=1)
    assert long_entry.primary.kind is SourceKind.YOUTUBE
    search_mock.assert_not_awaited()
    assert cog._recommendation_source(long_entry.meta) == ""

    # Explicit mix title skips TIDAL matching even when duration is unknown/short
    mix_video = YouTubeVideoMetadata("abcdefghijk", "1 Hour Chill Music Mix", "DJ Channel", 600, None)
    mix_entry = await cog._youtube_entry(mix_video, requester_id=1)
    assert mix_entry.primary.kind is SourceKind.YOUTUBE
    search_mock.assert_not_awaited()

    # Normal track still attempts TIDAL matching
    normal_video = YouTubeVideoMetadata("abcdefghijk", "Song (Extended Mix)", "Artist", 240, None)
    await cog._youtube_entry(normal_video, requester_id=1)
    assert search_mock.await_count == 1

    # Duration mismatch rejects a 180s TIDAL match for a 700s YouTube video
    short_track = SimpleNamespace(
        id=99, name="Real Song", full_name="Real Song", duration=180,
        artist=SimpleNamespace(name="Real Artist"),
        artists=[SimpleNamespace(name="Real Artist")],
    )
    monkeypatch.setattr(type(cog.tidal), "search", AsyncMock(return_value=[short_track]))
    long_song = YouTubeVideoMetadata("abcdefghijk", "Real Song", "Real Artist", 700, None)
    result = await cog._youtube_entry(long_song, requester_id=1)
    assert result.primary.kind is SourceKind.YOUTUBE


def test_commands_use_app_commands_range_for_integer_slash_options() -> None:
    import subprocess
    import sys
    from pathlib import Path

    script = (
        "from __future__ import annotations\n"
        "import discord\n"
        "from discord import app_commands\n"
        "from discord.ext import commands\n"
        "class T(commands.Cog):\n"
        "    @commands.hybrid_command()\n"
        "    async def volume_command(self, ctx: commands.Context, percent: app_commands.Range[int, 0, 150] | None = None) -> None: pass\n"
        "    @commands.hybrid_command()\n"
        "    async def remove_command(self, ctx: commands.Context, index: app_commands.Range[int, 1]) -> None: pass\n"
        "    @commands.hybrid_command()\n"
        "    async def move_command(self, ctx: commands.Context, index: app_commands.Range[int, 1], destination: app_commands.Range[int, 1]) -> None: pass\n"
        "vp = T.volume_command.app_command.parameters[0]\n"
        "assert vp.type is discord.AppCommandOptionType.integer and vp.min_value == 0 and vp.max_value == 150 and not vp.required, vp\n"
        "rp = T.remove_command.app_command.parameters[0]\n"
        "assert rp.type is discord.AppCommandOptionType.integer and rp.min_value == 1 and rp.required, rp\n"
        "mp = T.move_command.app_command.parameters\n"
        "assert all(p.type is discord.AppCommandOptionType.integer and p.min_value == 1 and p.required for p in mp), mp\n"
    )
    res = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stdout + res.stderr

    import re

    src = (Path(__file__).resolve().parents[1] / "commands.py").read_text(encoding="utf-8")
    assert re.search(r"(?<!app_)commands\.Range\b", src) is None
    assert "app_commands.Range[int, 0, 150]" in src
    assert "app_commands.Range[int, 1]" in src


def test_info_json_pins_davey_below_0_2() -> None:
    import json
    from pathlib import Path

    info_path = Path(__file__).resolve().parents[1] / "info.json"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    assert "davey>=0.1.0,<0.2" in info["requirements"]
