"""Regression tests for bounded, shared provider workloads."""

from __future__ import annotations

import asyncio
import importlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from TidalPlayerExp.tests.conftest import make_entry
from TidalPlayerExp.domain.matching import select_best_tidal_track
from TidalPlayerExp.ui.embeds import display_duration
from TidalPlayerExp.ui.embeds import Messages


def test_queued_embed_delete_delay_is_one_minute(cog) -> None:
    module = importlib.import_module(cog.__class__.__module__)
    assert module.QUEUED_EMBED_DELETE_DELAY == 60.0


def test_non_latin_catalog_match_is_not_discarded() -> None:
    track = SimpleNamespace(
        name="夜に駆ける",
        full_name=None,
        artist=SimpleNamespace(name="YOASOBI"),
    )

    assert select_best_tidal_track("YOASOBI 夜に駆ける", [track]) is track


@pytest.mark.asyncio
async def test_equivalent_search_queries_share_cache_entry(cog) -> None:
    cog.tidal.session.search = MagicMock(return_value={"tracks": []})

    await cog.tidal.search("  Artist   Track  ")
    await cog.tidal.search("artist track")

    assert cog.tidal.session.search.call_count == 1
    # Cache key is normalized (call_count == 1), while the provider receives the
    # whitespace-collapsed original spelling so punctuation/casing stay intact.
    assert cog.tidal.session.search.call_args.args[0] == "Artist Track"


def test_controller_duration_formats_hour_long_tracks() -> None:
    assert display_duration({"duration": 3661}) == "1:01:01"


@pytest.mark.asyncio
async def test_controller_stop_defers_before_session_io(cog, native_session) -> None:
    events = []
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=10),
        response=SimpleNamespace(defer=AsyncMock(side_effect=lambda: events.append("defer"))),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    native_session.stop.side_effect = lambda **kwargs: events.append("stop")
    await cog.controller_stop(interaction)
    assert events == ["defer", "stop"]
    native_session.stop.assert_awaited_once_with(clear_queue=True)


@pytest.mark.asyncio
async def test_controller_pause_defers_before_session_lookup(cog) -> None:
    events = []
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=11),
        response=SimpleNamespace(defer=AsyncMock(side_effect=lambda: events.append("defer"))),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    async def get_session(guild_id):
        events.append("session")
        return None

    cog.backend = SimpleNamespace(get=get_session)
    await cog.controller_toggle_pause(interaction)
    assert events == ["defer", "session"]
    interaction.followup.send.assert_awaited_once_with(
        "No active player is available.", ephemeral=True
    )


@pytest.mark.asyncio
async def test_controller_autoplay_defers_before_config_read(cog) -> None:
    events: list[str] = []

    class Setting:
        async def __call__(self):
            events.append("config")
            return False

        async def set(self, _value):
            events.append("set")

    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=12),
        response=SimpleNamespace(defer=AsyncMock(side_effect=lambda: events.append("defer"))),
    )
    cog.config.guild = MagicMock(return_value=SimpleNamespace(autoplay_enabled=Setting()))
    with (
        patch.object(
            type(cog), "can_change_guild_settings", new=AsyncMock(return_value=True)
        ),
        patch.object(type(cog), "_refresh_controller", new=AsyncMock()),
    ):
        await cog.controller_toggle_autoplay(interaction)

    assert events[:2] == ["defer", "config"]


@pytest.mark.asyncio
async def test_deferred_controller_refresh_edits_original_response(cog) -> None:
    guild_id = 13
    view = object()
    interaction = SimpleNamespace(
        response=SimpleNamespace(is_done=MagicMock(return_value=True)),
        edit_original_response=AsyncMock(),
        message=None,
    )
    with (
        patch.object(type(cog), "_controller_view", new=AsyncMock(return_value=view)),
        patch.object(
            type(cog), "_get_session_for_guild", new=AsyncMock(return_value=None)
        ),
    ):
        await cog._refresh_controller(guild_id, interaction)

    from discord import AllowedMentions
    interaction.edit_original_response.assert_awaited_once()
    assert interaction.edit_original_response.await_args.kwargs["view"] is view
    assert interaction.edit_original_response.await_args.kwargs["allowed_mentions"].to_dict() == AllowedMentions.none().to_dict()


@pytest.mark.asyncio
async def test_concurrent_identical_searches_share_one_tidal_request(cog) -> None:
    calls = 0
    result_track = SimpleNamespace(id=1, name="Track")

    def search(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        time.sleep(0.02)
        return {"tracks": [result_track]}

    cog.tidal.session.search = search

    results = await asyncio.gather(*(cog.tidal.search("artist track") for _ in range(12)))

    assert calls == 1
    assert all(result == [result_track] for result in results)


@pytest.mark.asyncio
async def test_cancelling_one_search_waiter_does_not_cancel_the_shared_request(cog) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    result_track = SimpleNamespace(id=2, name="Track")

    async def search_operation(*_args):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return [result_track]

    with patch.object(type(cog.tidal), "_search_uncached", new=AsyncMock(side_effect=search_operation)):
        first = asyncio.create_task(cog.tidal.search("artist track"))
        await started.wait()
        cancelled_waiter = asyncio.create_task(cog.tidal.search("artist track"))
        cancelled_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_waiter
        release.set()

        assert await first == [result_track]
        assert calls == 1


@pytest.mark.asyncio
async def test_recommendations_reserve_capacity_for_foreground_work(cog) -> None:
    active = 0
    peak_active = 0
    two_started = asyncio.Event()
    release = asyncio.Event()

    async def limited(_self, _guild_id, _meta):
        nonlocal active, peak_active
        active += 1
        peak_active = max(peak_active, active)
        if active == 2:
            two_started.set()
        await release.wait()
        active -= 1
        return []

    with patch.object(type(cog), "_radio_candidates_limited", new=limited):
        tasks = [asyncio.create_task(cog._radio_candidates(guild_id, {})) for guild_id in range(3)]
        await two_started.wait()
        assert peak_active == 2
        release.set()
        await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_lastfm_request_uses_the_reusable_async_session(cog) -> None:
    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self) -> None:
            return None

        async def json(self, *, content_type):
            assert content_type is None
            return {"similartracks": {"track": [{"name": "Song", "artist": {"name": "Artist"}}]}}

    session = SimpleNamespace(closed=False, get=MagicMock(return_value=Response()))
    cog._lastfm_session = session
    cog.bot.get_shared_api_tokens = AsyncMock(return_value={"api_key": "key"})

    assert await cog._lastfm_similar_tracks("Artist", "Song") == [("Artist", "Song")]
    session.get.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [False, True])
async def test_lastfm_bounds_results_and_skips_individual_malformed_tracks(cog, malformed):
    tracks = [{"name": f"Song {index}", "artist": {"name": "Artist"}} for index in range(100)]
    if malformed:
        tracks[1:3] = [None, {"name": "Broken", "artist": None}]
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = AsyncMock(return_value={"similartracks": {"track": tracks}})
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=None)
    cog._lastfm_session = SimpleNamespace(closed=False, get=MagicMock(return_value=request))
    cog.bot.get_shared_api_tokens = AsyncMock(return_value={"api_key": "key"})

    result = await cog._lastfm_similar_tracks("Artist", "Song", limit=4)

    expected = [0, 3] if malformed else [0, 1, 2, 3]
    assert result == [("Artist", f"Song {index}") for index in expected]


@pytest.mark.asyncio
async def test_lastfm_error_log_does_not_contain_api_key(cog, caplog) -> None:
    secret = "lastfm-secret-value"

    class FailingRequest:
        async def __aenter__(self):
            raise aiohttp.ClientError(f"https://example.invalid/?api_key={secret}")

        async def __aexit__(self, *_args):
            return None

    cog._lastfm_session = SimpleNamespace(
        closed=False,
        get=MagicMock(return_value=FailingRequest()),
    )
    cog.bot.get_shared_api_tokens = AsyncMock(return_value={"api_key": secret})

    assert await cog._lastfm_similar_tracks("Artist", "Song") == []
    assert secret not in caplog.text
    assert "https://" not in caplog.text
    assert "ClientError" in caplog.text


def test_provider_failure_logger_never_formats_exception_text(caplog) -> None:
    module = importlib.import_module("TidalPlayerExp.tidalplayer")
    secret = "signed-secret"

    module._log_provider_failure(
        "Tidal",
        "stream resolution",
        RuntimeError(f"https://stream.example/file?token={secret}"),
    )

    assert secret not in caplog.text
    assert "https://" not in caplog.text
    assert "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_autoplay_rejects_same_song_with_a_different_tidal_id(cog, native_session) -> None:
    previous = make_entry(1, title="Same Song")
    cog._remember_track(1, previous.meta)
    await cog.config.guild_from_id(1).autoplay_enabled.set(True)
    candidate = SimpleNamespace(id=2, name="Same Song", artist=SimpleNamespace(name="Artist"))
    cog.tidal = SimpleNamespace(is_logged_in=AsyncMock(return_value=True))
    cog._get_recommendations = AsyncMock(return_value=[candidate])
    await cog._run_autoplay(1, previous, 0)
    native_session.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_large_queue_metadata_does_not_drop_tracks_before_they_start(cog, native_session) -> None:
    entries = [make_entry(index) for index in range(1, 31)]
    native_session.current = entries[0]
    native_session.entries = entries[1:]
    cog._resend_controller_for_track_start = AsyncMock()
    cog._schedule_controller_recommendations = MagicMock()
    await cog.track_started(42, entries[0])
    assert cog._current_meta[42] == entries[0].meta
    assert native_session.snapshot().queued == tuple(entries[1:])


@pytest.mark.asyncio
async def test_fallback_recommendations_remove_alternate_tidal_ids_for_same_song(cog) -> None:
    first = SimpleNamespace(id=10, name="Suggested", artist=SimpleNamespace(name="Artist"))
    alternate = SimpleNamespace(id=11, name="Suggested", artist=SimpleNamespace(name="Artist"))
    distinct = SimpleNamespace(id=12, name="Different", artist=SimpleNamespace(name="Artist"))

    with (
        patch.object(type(cog), "_lastfm_similar_tracks", new=AsyncMock(return_value=[])),
        patch.object(type(cog.tidal), "search", new=AsyncMock(return_value=[first, alternate, distinct])),
    ):
        candidates = await cog._radio_candidates_limited(
            1,
            {
                "title": "Current",
                "artist": "Artist",
                "album": None,
                "duration": 120,
                "quality": "LOSSLESS",
                "image": None,
                "share_url": None,
                "audio_resolution": None,
                "track_id": 1,
            },
        )

    assert candidates == [first, distinct]


@pytest.mark.asyncio
async def test_batch_controller_state_is_initialized_only_after_playback_starts(cog, native_session) -> None:
    meta = make_entry(77).meta
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=77),
        author=SimpleNamespace(id=5),
        channel=SimpleNamespace(id=10),
    )
    queued, skipped, reason = await cog._queue_resolved_chunk(
        ctx, native_session, [(SimpleNamespace(id=77), meta)], asyncio.Event(),
    )
    assert (queued, skipped) == (1, 0)
    assert reason is None
    assert not cog._current_meta
    assert not cog._controller_meta
    native_session.current = native_session.entries.pop(0)
    cog._resend_controller_for_track_start = AsyncMock()
    cog._schedule_controller_recommendations = MagicMock()
    await cog.track_started(77, native_session.current)
    assert cog._current_meta[77] == meta
    assert cog._controller_meta[77] == meta


@pytest.mark.asyncio
async def test_youtube_import_stops_when_the_api_repeats_a_page_token(cog) -> None:
    responses = iter((
        {
            "items": [{"snippet": {"title": "First track"}}],
            "nextPageToken": "repeat-token",
        },
        {
            "items": [{"snippet": {"title": "Repeated page"}}],
            "nextPageToken": "repeat-token",
        },
        {"items": [], "nextPageToken": None},
    ))
    request_count = 0

    class PlaylistItems:
        def list(self, **_kwargs):
            return SimpleNamespace(execute=lambda: next(responses))

    cog.yt = SimpleNamespace(playlistItems=lambda: PlaylistItems())

    async def run_blocking(_handler, operation, **_kwargs):
        nonlocal request_count
        request_count += 1
        return operation()

    with patch.object(type(cog.tidal), "_run_blocking", new=run_blocking):
        tracks, truncated = await cog._fetch_all_youtube_tracks("playlist")

    assert [item["snippet"]["title"] for item in tracks] == ["First track", "Repeated page"]
    assert truncated is True
    assert request_count == 2


@pytest.mark.asyncio
async def test_youtube_import_handles_a_malformed_api_response_without_crashing(cog) -> None:
    cog.yt = SimpleNamespace(
        playlistItems=lambda: SimpleNamespace(
            list=lambda **_kwargs: SimpleNamespace(execute=lambda: "not a response object")
        )
    )

    async def run_blocking(_handler, operation, **_kwargs):
        return operation()

    with patch.object(type(cog.tidal), "_run_blocking", new=run_blocking):
        tracks, truncated = await cog._fetch_all_youtube_tracks("playlist")

    assert tracks == []
    assert truncated is True


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"items": [{}]}])
async def test_youtube_playlist_missing_decorative_metadata_allows_keyless_fallback(
    cog, native_session, payload
) -> None:
    request = SimpleNamespace(execute=lambda: payload)
    playlists = SimpleNamespace(list=lambda **_kwargs: request)
    cog.yt = SimpleNamespace(playlists=lambda: playlists)
    from TidalPlayerExp.tests.test_youtube_fallback import _context
    ctx = _context()
    fetch_tracks = AsyncMock(return_value=([], False))
    cog.youtube_resolver.fetch_playlist = AsyncMock(return_value=())

    async def run_blocking(_handler, operation, **_kwargs):
        return operation()

    with (
        patch.object(type(cog.tidal), "_run_blocking", new=run_blocking),
        patch.object(type(cog), "_fetch_all_youtube_tracks", new=fetch_tracks),
        patch.object(type(cog), "_prepare_playback_session", new=AsyncMock(return_value=native_session)),
    ):
        await cog._handle_youtube_playlist(ctx, "PL123")

    fetch_tracks.assert_awaited_once_with("PL123")
    cog.youtube_resolver.fetch_playlist.assert_awaited_once_with("PL123", 100)
    native_session.enqueue.assert_not_awaited()
    assert ctx.send.return_value.edit.await_args.kwargs["embed"].description == Messages.ERROR_NO_TRACKS_FOUND


@pytest.mark.asyncio
async def test_finished_autoplay_task_does_not_remove_a_newer_task(cog, native_session) -> None:
    guild_id = 101
    await cog.config.guild_from_id(guild_id).autoplay_enabled.set(True)
    cog.tidal = SimpleNamespace(is_logged_in=AsyncMock(return_value=True))
    started, release = asyncio.Event(), asyncio.Event()

    async def recommendations(*args):
        started.set()
        await release.wait()
        return []

    cog._get_recommendations = recommendations
    first = asyncio.create_task(cog._run_autoplay(guild_id, make_entry(), 0))
    cog._autoplay_tasks[guild_id] = first
    await started.wait()
    replacement = asyncio.create_task(asyncio.Event().wait())
    cog._autoplay_tasks[guild_id] = replacement
    release.set()
    try:
        await first
        assert cog._autoplay_tasks[guild_id] is replacement
    finally:
        replacement.cancel()
        await asyncio.gather(replacement, return_exceptions=True)


@pytest.mark.asyncio
async def test_abandoned_recommendation_task_releases_its_slot(cog) -> None:
    guild_id = 104
    started, release = asyncio.Event(), asyncio.Event()

    async def candidates(*_args):
        started.set()
        await release.wait()
        return []

    cog._radio_candidates = candidates
    waiter = asyncio.create_task(cog._get_recommendations(guild_id, {"track_id": "123"}))
    await started.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    release.set()
    for _ in range(3):
        await asyncio.sleep(0)

    assert guild_id not in cog._recommendation_tasks
    assert guild_id not in cog._recommendation_task_sources


@pytest.mark.asyncio
async def test_controller_stop_cancels_recommendation_work(cog) -> None:
    guild_id = 102
    pending = asyncio.Event()
    recommendation_task = asyncio.create_task(pending.wait())
    controller_task = asyncio.create_task(pending.wait())
    cog._recommendation_tasks[guild_id] = recommendation_task
    cog._recommendation_task_sources[guild_id] = "id:1"
    cog._controller_recommendation_tasks[guild_id] = controller_task
    cog._recommendation_cache[guild_id] = ("id:1", [])
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    try:
        cog.backend = SimpleNamespace(get=AsyncMock(return_value=None))
        await cog.controller_stop(interaction)
        await asyncio.sleep(0)

        assert recommendation_task.cancelled()
        assert controller_task.cancelled()
        assert guild_id not in cog._recommendation_tasks
        assert guild_id not in cog._controller_recommendation_tasks
        assert guild_id not in cog._recommendation_task_sources
        assert guild_id not in cog._recommendation_cache
    finally:
        recommendation_task.cancel()
        controller_task.cancel()
        await asyncio.gather(recommendation_task, controller_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_recommendation_cannot_queue_a_song_already_in_the_queue(cog, native_session) -> None:
    native_session.entries = [make_entry(2, title="Suggested")]
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=103), user=SimpleNamespace(id=5),
        response=SimpleNamespace(is_done=MagicMock(return_value=True)),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    candidate = SimpleNamespace(id=2, name="Suggested", artist=SimpleNamespace(name="Artist"))
    cog._extract_meta = AsyncMock()
    assert await cog.queue_recommendation(interaction, candidate) == "duplicate"
    cog._extract_meta.assert_not_awaited()
    native_session.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_suggested_queue_confirmation_is_scheduled_for_deletion(cog, native_session) -> None:
    queued_message = SimpleNamespace()
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=104), user=SimpleNamespace(id=5),
        response=SimpleNamespace(is_done=MagicMock(return_value=True)),
        followup=SimpleNamespace(send=AsyncMock(return_value=queued_message)),
    )
    meta = make_entry(2, title="Suggested").meta
    candidate = SimpleNamespace(id=2, name="Suggested", artist=SimpleNamespace(name="Artist"))
    with (
        patch.object(type(cog), "_extract_meta", new=AsyncMock(return_value=meta)),
        patch.object(type(cog), "_delete_after", new=AsyncMock()) as delete_after,
    ):
        assert await cog.queue_recommendation(interaction, candidate) == "queued"
        await asyncio.gather(*cog._tasks)
    assert native_session.entries[0].primary.identifier == "2"
    interaction.followup.send.assert_awaited_once()
    delete_after.assert_awaited_once_with(queued_message, 60.0)


@pytest.mark.asyncio
async def test_temporary_message_task_removes_itself_from_registry(cog) -> None:
    message = SimpleNamespace(delete=AsyncMock())
    task = asyncio.create_task(cog._delete_after(message, 0.0))
    cog._tasks.add(task)

    await task
    await asyncio.sleep(0)

    message.delete.assert_awaited_once()
    assert task not in cog._tasks
