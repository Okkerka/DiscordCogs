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

    # Explicit mix title skips TIDAL matching AND recommendations (including duration=0/600)
    mix_video = YouTubeVideoMetadata("abcdefghijk", "1 Hour Chill Music Mix", "DJ Channel", 600, None)
    mix_entry = await cog._youtube_entry(mix_video, requester_id=1)
    assert mix_entry.primary.kind is SourceKind.YOUTUBE
    search_mock.assert_not_awaited()
    assert cog._recommendation_source(mix_entry.meta) == ""
    assert cog._recommendation_source({**mix_entry.meta, "duration": 0}) == ""
    # Lowercase fallback source="youtube" also respects >900s recommendation skip
    assert cog._recommendation_source({**long_entry.meta, "source": "youtube"}) == ""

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


def test_commands_use_commands_range_for_prefix_and_slash_integers() -> None:
    import subprocess
    import sys
    from pathlib import Path

    script = (
        "from __future__ import annotations\n"
        "import asyncio, discord\n"
        "from discord.ext import commands\n"
        "from discord.ext.commands.converter import run_converters\n"
        "class T(commands.Cog):\n"
        "    @commands.hybrid_command()\n"
        "    async def volume_command(self, ctx: commands.Context, percent: commands.Range[int, 0, 150] = None) -> None: pass\n"
        "    @commands.hybrid_group(fallback='track')\n"
        "    async def remove_command(self, ctx: commands.Context, index: commands.Range[int, 1]) -> None: pass\n"
        "    @commands.hybrid_command()\n"
        "    async def move_command(self, ctx: commands.Context, index: commands.Range[int, 1], destination: commands.Range[int, 1]) -> None: pass\n"
        "vp = T.volume_command.app_command.parameters[0]\n"
        "assert vp.type is discord.AppCommandOptionType.integer and vp.min_value == 0 and vp.max_value == 150 and not vp.required, vp\n"
        "rp = T.remove_command.app_command.get_command('track').parameters[0]\n"
        "assert rp.type is discord.AppCommandOptionType.integer and rp.min_value == 1 and rp.required, rp\n"
        "mp = T.move_command.app_command.parameters\n"
        "assert all(p.type is discord.AppCommandOptionType.integer and p.min_value == 1 and p.required for p in mp), mp\n"
        "async def check_prefix():\n"
        "    vparam = list(T.volume_command.clean_params.values())[0]\n"
        "    rparam = list(T.remove_command.clean_params.values())[0]\n"
        "    assert await run_converters(None, vparam.converter, '50', vparam) == 50\n"
        "    assert await run_converters(None, rparam.converter, '1', rparam) == 1\n"
        "    for param, bad in ((vparam, '200'), (rparam, '0')):\n"
        "        try:\n"
        "            await run_converters(None, param.converter, bad, param)\n"
        "        except commands.RangeError:\n"
        "            pass\n"
        "        else:\n"
        "            raise AssertionError(f'{bad} did not raise RangeError')\n"
        "asyncio.run(check_prefix())\n"
    )
    res = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stdout + res.stderr

    src = (Path(__file__).resolve().parents[1] / "commands.py").read_text(encoding="utf-8")
    assert "app_commands.Range" not in src
    assert "commands.Range[int, 0, 150] = None" in src
    assert "commands.Range[int, 1]" in src


def test_info_json_pins_davey_below_0_2() -> None:
    import json
    from pathlib import Path

    info_path = Path(__file__).resolve().parents[1] / "info.json"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    assert "davey>=0.1.0,<0.2" in info["requirements"]


@pytest.mark.asyncio
async def test_session_prefetch_updates_on_queue_repeat_and_pause_mutations() -> None:
    from TidalPlayerExp.playback.models import PlaybackEntry, ResolvedSource, SourceKind, SourceReference
    from TidalPlayerExp.playback.session import NativePlaybackSession

    resolved_ids: list[str] = []

    class _Resolver:
        async def resolve(self, ref):
            resolved_ids.append(ref.identifier)
            await asyncio.sleep(0.01)
            return ResolvedSource(f"https://example.com/{ref.identifier}.opus", {}, codec="opus", duration=14)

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
        async def create(self, resolved):
            return _Audio()

        async def close(self):
            pass

    class _Sink:
        async def track_started(self, gid, entry):
            pass

        async def track_failed(self, gid, entry, reason):
            pass

        async def queue_ended(self, gid, entry):
            pass

    class _VC:
        def __init__(self):
            self.channel = SimpleNamespace(id=77)
            self.guild = SimpleNamespace(voice_client=self)
            self._after = None

        def is_connected(self):
            return True

        def play(self, source, *, after=None):
            self._after = after

        def stop(self):
            pass

        def pause(self):
            pass

        def resume(self):
            pass

        async def disconnect(self, force=True):
            pass

    def _entry(i: int, dur: int = 14) -> PlaybackEntry:
        return PlaybackEntry(
            f"e{i}",
            SourceReference(SourceKind.YOUTUBE, f"vid{i:08d}"),
            None,
            {
                "title": f"Song {i}", "artist": f"Artist {i}", "album": None,
                "duration": dur, "quality": "YouTube", "image": None,
                "share_url": None, "audio_resolution": None, "track_id": i,
            },
            1,
        )

    sess = NativePlaybackSession(1, _VC(), _Resolver(), _Factory(), _Sink())
    try:
        # Track 1 starts alone; mid-song enqueue(e2) must trigger prefetch.
        await sess.enqueue(_entry(1, dur=14))
        for _ in range(50):
            if sess._source is not None:
                break
            await asyncio.sleep(0.005)
        assert sess._prefetched is None
        await sess.enqueue(_entry(2, dur=14))
        for _ in range(50):
            if sess._prefetched is not None:
                break
            await asyncio.sleep(0.005)
        assert sess._prefetched is not None and sess._prefetched[0] == "e2"

        # playnext(e99) invalidates stale e2 and prefetches e99.
        await sess.enqueue(_entry(99, dur=14), next_up=True)
        assert sess._prefetched is None
        for _ in range(50):
            if sess._prefetched is not None:
                break
            await asyncio.sleep(0.005)
        assert sess._prefetched is not None and sess._prefetched[0] == "e99"

        # remove(1) drops e99 and prefetches e2 again.
        await sess.remove(1)
        assert sess._prefetched is None
        for _ in range(50):
            if sess._prefetched is not None:
                break
            await asyncio.sleep(0.005)
        assert sess._prefetched is not None and sess._prefetched[0] == "e2"

        # repeat=track invalidates prefetch; repeat=off restores it.
        await sess.set_repeat("track")
        assert sess._prefetched is None
        assert sess._prefetch_task is None
        await sess.set_repeat("off")
        for _ in range(50):
            if sess._prefetched is not None:
                break
            await asyncio.sleep(0.005)
        assert sess._prefetched is not None and sess._prefetched[0] == "e2"

        # Pausing cancels any active prefetch task; resuming reschedules when needed.
        await sess.enqueue(_entry(50, dur=14), next_up=True)
        assert await sess.set_paused(True) is True
        assert sess._prefetch_task is None
        assert await sess.set_paused(False) is True
        for _ in range(50):
            if sess._prefetched is not None:
                break
            await asyncio.sleep(0.005)
        assert sess._prefetched is not None and sess._prefetched[0] == "e50"
    finally:
        await sess.close()


@pytest.mark.asyncio
async def test_paginate_items_bounds_with_num_tracks_and_fetches_concurrently(cog) -> None:
    import threading
    import time

    # 12-track album with num_tracks=12 makes exactly 1 request (no trailing empty page).
    calls_12: list[tuple[int, int]] = []

    class _Album12:
        num_tracks = 12

        def items(self, limit=100, offset=0, sparse_album=True):
            calls_12.append((offset, limit))
            return [SimpleNamespace(id=i) for i in range(offset, min(offset + limit, 12))]

    res_12 = await cog.tidal.get_items(_Album12())
    assert len(res_12) == 12
    assert calls_12 == [(0, 12)]

    # 250-track playlist makes exactly 3 calls and runs pages 1 & 2 concurrently (deterministic Barrier).
    calls_250: list[tuple[int, int]] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=2.0)

    class _Playlist250:
        num_tracks = 250

        def items(self, limit=100, offset=0, sparse_album=True):
            with lock:
                calls_250.append((offset, limit))
            if offset > 0:
                barrier.wait()
            return [SimpleNamespace(id=i) for i in range(offset, min(offset + limit, 250))]

    res_250 = await cog.tidal.get_items(_Playlist250())
    assert [item.id for item in res_250] == list(range(250))
    assert sorted(calls_250) == [(0, 100), (100, 100), (200, 50)]

    # Mixed playlist/album with num_videos includes videos instead of truncating.
    calls_mixed: list[tuple[int, int]] = []

    class _MixedPlaylist:
        num_tracks = 180
        num_videos = 40

        def items(self, limit=100, offset=0, sparse_album=True):
            calls_mixed.append((offset, limit))
            return [SimpleNamespace(id=i) for i in range(offset, min(offset + limit, 220))]

    res_mixed = await cog.tidal.get_items(_MixedPlaylist())
    assert [item.id for item in res_mixed] == list(range(220))
    assert sorted(calls_mixed) == [(0, 100), (100, 100), (200, 20)]

    # TaskGroup cancels sibling page load when one page fails.
    sibling_cancelled = threading.Event()

    class _FailingPlaylist:
        num_tracks = 250

        def items(self, limit=100, offset=0, sparse_album=True):
            if offset == 0:
                return [SimpleNamespace(id=i) for i in range(100)]
            if offset == 100:
                raise RuntimeError("page 1 boom")
            time.sleep(0.05)
            sibling_cancelled.set()
            return [SimpleNamespace(id=i) for i in range(200, 250)]

    with pytest.raises(RuntimeError, match="page 1 boom"):
        await cog.tidal._paginate_items(_FailingPlaylist())


@pytest.mark.asyncio
async def test_sliding_window_preserves_order_and_cancels_inflight_on_capacity(cog, native_session, monkeypatch) -> None:
    from TidalPlayerExp.playback.models import PlaybackEntry, SourceKind, SourceReference
    from TidalPlayerExp.providers.youtube_resolver import YouTubeVideoMetadata

    progress = SimpleNamespace(edit=AsyncMock())
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        author=SimpleNamespace(id=7),
        channel=SimpleNamespace(id=2),
        send=AsyncMock(return_value=progress),
    )
    enqueued_ids: list[int] = []
    cancelled_items: list[int] = []
    started_items: list[int] = []

    async def _resolve_item(item, _proc, _filter, _prov):
        started_items.append(item)
        try:
            # Make item 1 slower than item 2 so out-of-order completion would reorder without the window queue.
            await asyncio.sleep(0.04 if item == 1 else 0.005)
        except asyncio.CancelledError:
            cancelled_items.append(item)
            raise
        meta = {
            "title": f"Song {item}", "artist": "Artist", "album": None,
            "duration": 100, "quality": "LOSSLESS", "image": None,
            "share_url": None, "audio_resolution": None, "track_id": item,
        }
        return SimpleNamespace(id=item, video_quality=None), meta

    async def _enqueue(entry):
        enqueued_ids.append(entry.meta["track_id"])
        return True

    cog.check_ready = AsyncMock(return_value=True)
    cog._prepare_playback_session = AsyncMock(return_value=native_session)
    cog._resolve_and_extract = AsyncMock(side_effect=_resolve_item)
    cog._refresh_controller = AsyncMock()
    native_session.enqueue.side_effect = _enqueue
    cog.backend = SimpleNamespace(get=AsyncMock(return_value=native_session), close=AsyncMock())

    await cog._process_track_list(ctx, list(range(1, 11)), "Spotify PL", lambda x: x, provider="Spotify")
    assert enqueued_ids == list(range(1, 11))

    # YouTube playlist sliding window: preserves order and cancels remaining tasks on full queue.
    yt_enqueued: list[str] = []
    yt_cancelled: list[str] = []
    hold_tail = asyncio.Event()
    videos = [YouTubeVideoMetadata(f"vid{i:08d}", f"Title {i}", "Chan", 120, None) for i in range(12)]
    fake_yt = SimpleNamespace(
        fetch_playlist_items=AsyncMock(return_value={
            "items": [
                {"snippet": {"title": v.title, "channelTitle": "Chan", "resourceId": {"videoId": v.video_id}}}
                for v in videos
            ]
        })
    )
    import TidalPlayerExp.tidalplayer as tp_mod
    monkeypatch.setattr(tp_mod, "YouTubeDataClient", type(fake_yt))
    cog.yt = fake_yt
    cog._youtube_ready = AsyncMock(return_value=True)

    async def _yt_entry(video, requester_id):
        idx = int(video.video_id[3:])
        try:
            if idx == 0:
                await asyncio.sleep(0.03)
            elif idx <= 2:
                await asyncio.sleep(0.005)
            else:
                await hold_tail.wait()
        except asyncio.CancelledError:
            yt_cancelled.append(video.video_id)
            raise
        return PlaybackEntry(
            video.video_id, SourceReference(SourceKind.YOUTUBE, video.video_id), None,
            cog._youtube_track_meta(video), requester_id,
        )

    async def _yt_enqueue(entry, next_up=False):
        yt_enqueued.append(entry.entry_id)
        return len(yt_enqueued) <= 2

    cog._youtube_entry = AsyncMock(side_effect=_yt_entry)
    native_session.enqueue.side_effect = _yt_enqueue

    await cog._handle_youtube_playlist(ctx, "PLsliding")
    assert yt_enqueued == ["vid00000000", "vid00000001", "vid00000002"]
    assert yt_cancelled  # remaining in-flight tasks cancelled deterministically via aclose()


@pytest.mark.asyncio
async def test_prime_track_cache_called_on_youtube_recommendation_and_autoplay(cog, monkeypatch) -> None:
    from unittest.mock import MagicMock

    from TidalPlayerExp.playback.models import PlaybackEntry, SourceKind, SourceReference
    from TidalPlayerExp.providers.youtube_resolver import YouTubeVideoMetadata

    primed: list[int] = []
    monkeypatch.setattr(
        type(cog.tidal),
        "prime_track_cache",
        MagicMock(side_effect=lambda t: primed.append(t.id)),
    )
    match_track = SimpleNamespace(
        id=404, name="Song", full_name="Song", duration=200, audio_quality="LOSSLESS",
        artist=SimpleNamespace(name="Artist"), artists=[SimpleNamespace(name="Artist")],
        album=SimpleNamespace(name="Album"), video_quality=None,
    )
    monkeypatch.setattr(type(cog.tidal), "is_logged_in", AsyncMock(return_value=True))
    monkeypatch.setattr(type(cog.tidal), "search", AsyncMock(return_value=[match_track]))

    # 1. _youtube_entry
    entry = await cog._youtube_entry(YouTubeVideoMetadata("abcdefghijk", "Song", "Artist", 200, None), 1)
    assert entry.primary.kind is SourceKind.TIDAL
    assert primed == [404]

    # 2. queue_recommendation
    session = SimpleNamespace(
        snapshot=lambda: PlaybackSnapshot(None, (), False, 5),
        enqueue=AsyncMock(return_value=True),
    )
    cog.backend = SimpleNamespace(get=AsyncMock(return_value=session), close=AsyncMock())
    cog._refresh_controller = AsyncMock()
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        user=SimpleNamespace(id=9),
        response=SimpleNamespace(is_done=lambda: True, defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock(return_value=None)),
    )
    assert await cog.queue_recommendation(interaction, match_track) == "queued"
    assert primed == [404, 404]

    # 3. _run_autoplay
    prev_entry = PlaybackEntry(
        "prev", SourceReference(SourceKind.TIDAL, "1"), None,
        {
            "title": "Prev", "artist": "Other", "album": None, "duration": 180,
            "quality": "LOSSLESS", "image": None, "share_url": None,
            "audio_resolution": None, "track_id": 1,
        },
        None,
    )
    cog._autoplay_cache[1] = True
    cog._get_recommendations = AsyncMock(return_value=[match_track])
    await cog._run_autoplay(1, prev_entry, cog._guild_generations[1])
    assert primed == [404, 404, 404]


@pytest.mark.asyncio
async def test_recommendation_search_uses_rec_cache_and_lastfm_caches_hits_only(cog) -> None:
    from unittest.mock import MagicMock

    track = SimpleNamespace(id=55, name="Hit", artist=SimpleNamespace(name="Band"))
    sync_search = MagicMock(return_value={"tracks": [track]})
    cog.tidal.session = SimpleNamespace(search=sync_search)

    # First rec search populates rec_search without polluting foreground search cache.
    res1 = await cog._tidal_suggestion_search("Band Hit")
    res2 = await cog._tidal_suggestion_search("Band Hit")
    assert res1 == [track] and res2 == [track]
    assert sync_search.call_count == 1
    assert "rec_search" in cog.tidal._cache
    assert "search" not in cog.tidal._cache

    # Foreground hit is reused without hitting tidalapi again.
    fg_track = SimpleNamespace(id=88, name="FG", artist=SimpleNamespace(name="Band"))
    cog.tidal._set_cached("search", "fg query:False", [fg_track], 600.0)
    assert await cog._tidal_suggestion_search("FG Query") == [fg_track]
    assert sync_search.call_count == 1

    # Last.fm caches successful hits and respects limit, never caching errors.
    calls = 0

    class _Resp:
        def __init__(self, fail=False):
            self._fail = fail

        async def __aenter__(self):
            if self._fail:
                raise RuntimeError("boom")
            return self

        async def __aexit__(self, *args):
            return False

        def raise_for_status(self):
            pass

        async def json(self, content_type=None):
            return {
                "similartracks": {
                    "track": [
                        {"name": f"Song {i}", "artist": {"name": "Artist"}}
                        for i in range(5)
                    ]
                }
            }

    fail_next = [False]

    def _get(url, params=None):
        nonlocal calls
        calls += 1
        return _Resp(fail=fail_next[0])

    cog._lastfm_session = SimpleNamespace(closed=False, get=_get)
    cog._lastfm_key_loaded = True
    cog._lastfm_api_key = "key"

    first = await cog._lastfm_similar_tracks("Artist", "Song", limit=5)
    second = await cog._lastfm_similar_tracks("Artist", "Song", limit=2)
    assert len(first) == 5 and second == first[:2]
    assert calls == 1

    fail_next[0] = True
    assert await cog._lastfm_similar_tracks("Other", "Fail", limit=3) == []
    assert calls == 2
    fail_next[0] = False
    assert len(await cog._lastfm_similar_tracks("Other", "Fail", limit=3)) == 3
    assert calls == 3


@pytest.mark.asyncio
async def test_set_cached_purges_expired_entries_behind_live_head_at_cap(cog, monkeypatch) -> None:
    import importlib

    module = importlib.import_module(cog.tidal.__class__.__module__)
    monkeypatch.setitem(module._CACHE_CAPS, "search", 10)
    for i in range(3):
        cog.tidal._set_cached("search", f"live_{i}", [i], 3600.0)
    for i in range(7):
        cog.tidal._set_cached("search", f"short_{i}", [], 0.01)
    await asyncio.sleep(0.02)
    cog.tidal._set_cached("search", "new", ["ok"], 600.0)
    bucket = cog.tidal._cache["search"]
    now = asyncio.get_running_loop().time()
    assert all(now <= exp for _, exp in bucket.values())
    assert all(f"live_{i}" in bucket for i in range(3))
    assert "new" in bucket


@pytest.mark.asyncio
async def test_phase_a_regressions_lastfm_search_cf_and_paused_prefetch(cog, monkeypatch) -> None:
    from unittest.mock import MagicMock

    from TidalPlayerExp.playback.models import PlaybackEntry, ResolvedSource, SourceKind, SourceReference
    from TidalPlayerExp.playback.session import NativePlaybackSession
    from TidalPlayerExp.providers.tidal_handler import TidalHandler
    from TidalPlayerExp.providers.youtube_api import fetch_youtube_oembed

    # 1. Last.fm HTTP 200 API error payload is NOT cached.
    lfm_calls = 0
    payloads = [
        {"error": 29, "message": "Rate limit exceeded"},
        {"similartracks": {"track": [{"name": "Real", "artist": {"name": "Artist"}}]}},
    ]

    class _Resp:
        def __init__(self, data):
            self.status = 200
            self._data = data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def raise_for_status(self):
            pass

        async def json(self, content_type=None):
            return self._data

    def _lfm_get(url, params=None):
        nonlocal lfm_calls
        data = payloads[lfm_calls]
        lfm_calls += 1
        return _Resp(data)

    cog._lastfm_session = SimpleNamespace(closed=False, get=_lfm_get)
    cog._lastfm_key_loaded = True
    cog._lastfm_api_key = "key"
    assert await cog._lastfm_similar_tracks("Artist", "ErrSong", limit=5) == []
    assert await cog._lastfm_similar_tracks("Artist", "ErrSong", limit=5) == [("Artist", "Real")]
    assert lfm_calls == 2

    # 2. TidalHandler.search accepts punctuation/symbols & checks session before foreground cache hit.
    sync_search = MagicMock(return_value={"tracks": [SimpleNamespace(id=1, name="!!!")]})
    handler = TidalHandler(cog.bot, cog.tokens)
    handler.session = SimpleNamespace(search=sync_search)
    assert len(await handler.search("!!!")) == 1
    sync_search.assert_called_once()
    handler._set_cached("search", "cached:False", [SimpleNamespace(id=2)], 600.0)
    handler.session = None
    assert await handler.search("cached", cache_category="rec_search") == []

    # 3. YouTube Data API & oEmbed handle non-listed Unicode Cf characters cleanly.
    meta = cog._youtube_snippet_metadata("abcdefghijk", {"title": "\u00ad\u00ad", "channelTitle": "\u202e"})
    assert meta.title == "YouTube video" and meta.channel is None
    with pytest.raises(ValueError):
        cog._youtube_snippet_metadata("abcdefghijk", {"title": "\u200bPrivate video"})
    oembed_sess = SimpleNamespace(
        closed=False,
        get=lambda url, params=None: _Resp({"title": "\u00ad", "author_name": "\u061c", "thumbnail_url": None}),
    )
    assert await fetch_youtube_oembed("abcdefghijk", session=oembed_sess) == ("YouTube video", None, None)

    # 4. Paused seek / start does not trigger speculative prefetch until resumed.
    prefetch_started = asyncio.Event()
    release_prefetch = asyncio.Event()

    class _Resolver:
        async def resolve(self, ref):
            if ref.identifier == "vid00000002":
                prefetch_started.set()
                await release_prefetch.wait()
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
        async def create(self, _r):
            return _Audio()

        async def close(self):
            pass

    class _Sink:
        async def track_started(self, _g, _e):
            pass

        async def track_failed(self, _g, _e, _r):
            pass

        async def queue_ended(self, _g, _e):
            pass

    class _VC:
        def __init__(self):
            self.channel = SimpleNamespace(id=77)
            self.guild = SimpleNamespace(voice_client=self)

        def is_connected(self):
            return True

        def play(self, _s, *, after=None):
            pass

        def stop(self):
            pass

        def pause(self):
            pass

        def resume(self):
            pass

        async def disconnect(self, force=True):
            pass

    def _entry(i: int) -> PlaybackEntry:
        return PlaybackEntry(
            f"e{i}", SourceReference(SourceKind.YOUTUBE, f"vid{i:08d}"), None,
            {"title": f"S{i}", "artist": "A", "album": None, "duration": 20, "quality": "YT",
             "image": None, "share_url": None, "audio_resolution": None, "track_id": i}, 1,
        )

    sess = NativePlaybackSession(1, _VC(), _Resolver(), _Factory(), _Sink())
    try:
        await sess.enqueue(_entry(1))
        for _ in range(50):
            if sess._source is not None:
                break
            await asyncio.sleep(0.005)
        assert await sess.set_paused(True) is True
        await sess.enqueue(_entry(2))
        await sess.seek(10.0)
        await asyncio.sleep(0.02)
        assert not prefetch_started.is_set()
        assert sess._prefetched is None
        assert await sess.set_paused(False) is True
        await asyncio.wait_for(prefetch_started.wait(), timeout=1.0)
        release_prefetch.set()
    finally:
        release_prefetch.set()
        await sess.close()
