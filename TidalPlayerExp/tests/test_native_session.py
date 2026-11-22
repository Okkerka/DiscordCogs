"""Native session behavior with controlled network and voice boundaries."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from types import SimpleNamespace

import discord
import pytest

from TidalPlayerExp.playback.errors import PlaybackUnavailable
from TidalPlayerExp.playback.models import (
    PlaybackEntry,
    ResolvedSource,
    SourceKind,
    SourceReference,
)
from TidalPlayerExp.playback.session import NativePlaybackSession


def entry(number=1, **kwargs):
    return PlaybackEntry(
        str(number),
        SourceReference(SourceKind.TIDAL, str(number)),
        None,
        {
            "title": str(number),
            "artist": "Artist",
            "album": None,
            "duration": 20,
            "quality": "LOSSLESS",
            "image": None,
            "share_url": None,
            "audio_resolution": "24/96",
            "track_id": number,
        },
        42,
        **kwargs,
    )


class Source(discord.AudioSource):
    def __init__(self):
        self.cleanups = 0

    def read(self):
        return b"audio"

    def is_opus(self):
        return True

    def cleanup(self):
        self.cleanups += 1


class Voice:
    def __init__(self):
        self.guild = SimpleNamespace(voice_client=self)
        self.channel = SimpleNamespace(id=99)
        self.connected = True
        self.played = []
        self.callbacks = []
        self.stops = 0
        self.disconnects = 0
        self.paused = False

    def is_connected(self):
        return self.connected

    def play(self, source, *, after):
        assert self.connected
        self.played.append(source)
        self.callbacks.append(after)

    def stop(self):
        self.stops += 1
        if self.callbacks:
            self.callbacks[-1](None)

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    async def disconnect(self, *, force=False):
        self.disconnects += 1
        self.connected = False


class Resolver:
    def __init__(self):
        self.calls = []
        self.entered = asyncio.Event()
        self.gate = None
        self.fail = set()

    async def resolve(self, reference):
        self.calls.append(reference)
        self.entered.set()
        if self.gate:
            await self.gate.wait()
        if reference.kind in self.fail:
            raise RuntimeError("private signed URL")
        return ResolvedSource("https://example.com/audio", {})

    async def close(self):
        pass


class Factory:
    def __init__(self):
        self.sources = []
        self.entered = asyncio.Event()
        self.gate = None

    async def create(self, resolved):
        self.entered.set()
        if self.gate:
            await self.gate.wait()
        source = Source()
        self.sources.append(source)
        return source

    async def close(self):
        pass


class Sink:
    def __init__(self):
        self.events = asyncio.Queue()
        self.started = []
        self.failed = []
        self.ended = []
        self.reenter = None
        self.raise_error = False

    async def track_started(self, guild_id, current):
        self.started.append(current)
        await self.events.put("started")
        if self.reenter:
            await self.reenter()
        if self.raise_error:
            raise RuntimeError("private signed URL")

    async def track_failed(self, guild_id, current, reason):
        self.failed.append((current, reason))
        await self.events.put("failed")

    async def queue_ended(self, guild_id, previous):
        self.ended.append(previous)
        await self.events.put("ended")

    async def expect(self, expected):
        assert await asyncio.wait_for(self.events.get(), 2) == expected


def setup(**kwargs):
    voice, resolver, factory, sink = Voice(), Resolver(), Factory(), Sink()
    session = NativePlaybackSession(1, voice, resolver, factory, sink, **kwargs)
    return session, voice, resolver, factory, sink


@pytest.mark.asyncio
@pytest.mark.parametrize("known_duration, resolved_duration, expected", [(0, 243, 243), (180, 243, 180), (0, None, 0)])
@pytest.mark.parametrize("use_fallback", [False, True])
async def test_playback_publishes_missing_youtube_duration_without_overwriting_known_metadata(
    known_duration, resolved_duration, expected, use_fallback,
):
    voice, factory, sink = Voice(), Factory(), Sink()

    class DurationResolver(Resolver):
        async def resolve(self, reference):
            await super().resolve(reference)
            return ResolvedSource("https://example.com/audio", {}, duration=resolved_duration)

    resolver = DurationResolver()
    reference = SourceReference(SourceKind.YOUTUBE, "dQw4w9WgXcQ")
    youtube_meta = {**entry().meta, "duration": known_duration, "source": "YouTube", "track_id": None}
    original = (
        replace(entry(), fallback=reference, fallback_meta=youtube_meta)
        if use_fallback else replace(entry(), primary=reference, meta=youtube_meta)
    )
    if use_fallback:
        resolver.fail.add(SourceKind.TIDAL)
    session = NativePlaybackSession(1, voice, resolver, factory, sink)
    try:
        assert await session.enqueue(original)
        await sink.expect("started")
        current = session.snapshot().current
        assert current.primary == reference
        assert current.meta["duration"] == expected
        assert sink.started[0].meta["duration"] == expected
        assert current.entry_id == original.entry_id
        assert current.meta["source"].casefold() == "youtube"
        assert youtube_meta["duration"] == known_duration
        assert (original.fallback_meta if use_fallback else original.meta)["duration"] == known_duration
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("known, detected, expected", [(0, 15, 15), (120, 15, 120), (0, None, 0), (0, True, 0), (0, -1, 0)])
async def test_audio_duration_reaches_start_event_without_mutating_queued_metadata(known, detected, expected):
    class DurationFactory(Factory):
        async def create(self, resolved):
            audio = await super().create(resolved)
            audio.duration = detected
            return audio

    voice, resolver, factory, sink = Voice(), Resolver(), DurationFactory(), Sink()
    original = replace(entry(), primary=SourceReference(SourceKind.ATTACHMENT, "a" * 32),
                       meta={**entry().meta, "duration": known, "source": "Uploaded file"})
    session = NativePlaybackSession(1, voice, resolver, factory, sink)
    try:
        assert await session.enqueue(original)
        await sink.expect("started")
        assert sink.started[0].meta["duration"] == expected
        assert session.snapshot().current.meta["duration"] == expected
        assert original.meta["duration"] == known
    finally:
        await session.close()
    assert factory.sources[0].cleanups == 1


@pytest.mark.asyncio
async def test_source_start_delay_defers_creation_until_the_media_is_fetchable():
    class DelayedResolver(Resolver):
        async def resolve(self, reference):
            await super().resolve(reference)
            return ResolvedSource("https://example.com/audio", {}, start_delay=0.3)

    voice, factory, sink = Voice(), Factory(), Sink()
    resolver = DelayedResolver()
    session = NativePlaybackSession(1, voice, resolver, factory, sink)
    try:
        assert await session.enqueue(entry())
        await asyncio.wait_for(resolver.entered.wait(), 1)
        await asyncio.sleep(0.05)
        assert not factory.entered.is_set()
        await sink.expect("started")
        assert factory.entered.is_set()
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_pause_during_rebuffer_starts_the_replacement_paused():
    voice, resolver, factory, sink = Voice(), Resolver(), Factory(), Sink()
    session = NativePlaybackSession(1, voice, resolver, factory, sink)
    try:
        assert await session.enqueue(entry())
        await sink.expect("started")

        factory.entered.clear()
        factory.gate = asyncio.Event()
        seeking = asyncio.create_task(session.seek(5))
        await factory.entered.wait()

        # The replacement source is still loading: the click must be recorded
        # instead of being dropped or inverted.
        assert await session.set_paused(True) is True
        factory.gate.set()
        assert await seeking is True
        await sink.expect("started")

        assert sink.started[-1].start_time == 5
        assert session.snapshot().paused is True
        assert voice.paused is True
    finally:
        await session.close()


class StrictVoice(Voice):
    """Discord's voice client rejects pause/resume while nothing is playing."""

    def __init__(self):
        super().__init__()
        self.playing = False

    def play(self, source, *, after):
        super().play(source, after=after)
        self.playing = True

    def stop(self):
        self.playing = False
        super().stop()

    def pause(self):
        if not self.playing:
            raise RuntimeError("nothing is playing")
        self.paused = True

    def resume(self):
        if not self.playing:
            raise RuntimeError("nothing is playing")
        self.paused = False


@pytest.mark.asyncio
async def test_pause_during_source_teardown_is_recorded_for_the_next_entry():
    """Clicks between a stop and the old source's cleanup must record intent.

    In that window the session owns neither a current entry nor (yet) a
    replacement, but the old audio source still lingers on the session while a
    thread cleans it up. ``set_paused`` must not direct the click at that
    half-dead source: the recording surfaces as a paused start of the next
    queued track.
    """
    import threading

    voice, resolver, factory, sink = StrictVoice(), Resolver(), Factory(), Sink()
    session = NativePlaybackSession(1, voice, resolver, factory, sink)
    release_cleanup = threading.Event()
    try:
        assert await session.enqueue(entry())
        await sink.expect("started")
        source = factory.sources[0]
        original_cleanup = source.cleanup
        entered_cleanup = asyncio.Event()

        def blocking_cleanup() -> None:
            entered_cleanup.set()
            release_cleanup.wait(2)
            original_cleanup()

        source.cleanup = blocking_cleanup
        assert await session.enqueue(entry(2))
        skipping = asyncio.create_task(session.skip())
        await asyncio.wait_for(entered_cleanup.wait(), 2)

        # The old source's cleanup is still unwinding: nothing is playing.
        assert await session.set_paused(True) is True
        release_cleanup.set()
        assert await skipping is True
        # The successor starts with a recorded paused intent instead of a
        # pause command fired at an already-stopped source.
        assert voice.played[-1] is not None
        await sink.expect("started")
        assert session.snapshot().paused is True
        assert voice.paused is True
    finally:
        release_cleanup.set()
        await session.close()


@pytest.mark.asyncio
async def test_scoped_skip_refuses_a_naturally_replaced_current_entry():
    """A stale panel click must not discard the track that already advanced."""
    session, voice, resolver, factory, sink = setup()
    try:
        assert await session.enqueue(entry(1))
        assert await session.enqueue(entry(2))
        await sink.expect("started")
        shown = session.snapshot().current
        callback = voice.callbacks[0]
        await asyncio.to_thread(callback, None)
        await sink.expect("started")
        assert session.snapshot().current.entry_id == "2"

        assert await session.skip(entry_id=shown.entry_id) is False
        assert session.snapshot().current.entry_id == "2"
        assert session.snapshot().queued == ()
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_skip_inside_a_rebuffer_window_drops_the_parked_replacement():
    """A click between the seek's park and the replacement's start still acts.

    The seek parked the same song while its old source is still cleaning up,
    so the replacement is waiting in `_next_entry` with no current track: the
    click must drop the parked song instead of reporting "nothing to skip".
    """
    session, voice, resolver, factory, sink = setup()
    release = threading.Event()
    try:
        assert await session.enqueue(entry(1))
        await sink.expect("started")
        shown = session.snapshot().current
        source = factory.sources[0]
        original_cleanup = source.cleanup
        entered = asyncio.Event()

        def blocking_cleanup() -> None:
            entered.set()
            release.wait(2)
            original_cleanup()

        source.cleanup = blocking_cleanup
        seeking = asyncio.create_task(session.seek(5))
        await asyncio.wait_for(entered.wait(), 2)

        assert await session.skip(entry_id=shown.entry_id) is True
        assert session.snapshot().current is None
        assert session.snapshot().paused is False
        release.set()
        await asyncio.gather(seeking)

        # The dropped rebuffer leaves an idle session: nothing replaced the
        # shown track, and a fresh enqueue starts unpaused.
        assert session.snapshot().queued == ()
        assert await session.enqueue(entry(2))
        await sink.expect("started")
        assert session.snapshot().current.entry_id == "2"
        assert session.snapshot().paused is False
    finally:
        release.set()
        await session.close()


@pytest.mark.asyncio
async def test_skip_inside_a_rebuffer_window_advances_to_queued_track():
    """Skipping a parked replacement must not strand the rest of the queue."""
    session, voice, resolver, factory, sink = setup()
    release = threading.Event()
    try:
        assert await session.enqueue(entry(1))
        assert await session.enqueue(entry(2))
        await sink.expect("started")
        shown = session.snapshot().current
        source = factory.sources[0]
        original_cleanup = source.cleanup
        entered = asyncio.Event()

        def blocking_cleanup() -> None:
            entered.set()
            release.wait(2)
            original_cleanup()

        source.cleanup = blocking_cleanup
        seeking = asyncio.create_task(session.seek(5))
        await asyncio.wait_for(entered.wait(), 2)

        assert await session.skip(entry_id=shown.entry_id) is True
        release.set()
        await asyncio.gather(seeking)

        await sink.expect("started")
        snapshot = session.snapshot()
        assert snapshot.current.entry_id == "2"
        assert snapshot.queued == ()
    finally:
        release.set()
        await session.close()


@pytest.mark.asyncio
async def test_unscoped_skip_inside_a_rebuffer_window_drops_the_replacement():
    session, voice, resolver, factory, sink = setup()
    release = threading.Event()
    try:
        assert await session.enqueue(entry(1))
        await sink.expect("started")
        source = factory.sources[0]
        original_cleanup = source.cleanup
        entered = asyncio.Event()

        def blocking_cleanup() -> None:
            entered.set()
            release.wait(2)
            original_cleanup()

        source.cleanup = blocking_cleanup
        seeking = asyncio.create_task(session.seek(5))
        await asyncio.wait_for(entered.wait(), 2)

        # "Skip whatever is playing" also applies to the pending song.
        assert await session.skip() is True
        release.set()
        await asyncio.gather(seeking)
        assert session.snapshot().current is None
        assert session.snapshot().queued == ()
    finally:
        release.set()
        await session.close()


@pytest.mark.asyncio
async def test_scoped_skip_refuses_an_unrelated_replacement_inside_the_window():
    session, voice, resolver, factory, sink = setup()
    release = threading.Event()
    try:
        assert await session.enqueue(entry(1))
        await sink.expect("started")
        source = factory.sources[0]
        original_cleanup = source.cleanup
        entered = asyncio.Event()

        def blocking_cleanup() -> None:
            entered.set()
            release.wait(2)
            original_cleanup()

        source.cleanup = blocking_cleanup
        seeking = asyncio.create_task(session.seek(5))
        await asyncio.wait_for(entered.wait(), 2)

        # The parked replacement belongs to entry "1"; a click naming another
        # entry is refused and the rebuffer continues.
        assert await session.skip(entry_id="999") is False
        release.set()
        await asyncio.gather(seeking)
        assert session.snapshot().current is not None
    finally:
        release.set()
        await session.close()


@pytest.mark.asyncio
async def test_dry_queue_discards_a_stale_pause_intent():
    """A pause click before the queue dries must not pause a later queue.

    The click is recorded while the finished track's source is still being
    cleaned up; once the queue runs dry nothing remains to honor it.
    """
    session, voice, resolver, factory, sink = setup()
    release_cleanup = threading.Event()
    try:
        assert await session.enqueue(entry(1))
        await sink.expect("started")
        source = factory.sources[0]
        original_cleanup = source.cleanup
        entered = asyncio.Event()

        def blocking_cleanup() -> None:
            entered.set()
            release_cleanup.wait(2)
            original_cleanup()

        source.cleanup = blocking_cleanup
        ending = asyncio.create_task(asyncio.to_thread(voice.callbacks[0], None))
        await asyncio.wait_for(entered.wait(), 2)

        # Recorded during the source-teardown window: the successor was still
        # possible when the click landed.
        assert await session.set_paused(True) is True
        release_cleanup.set()
        await asyncio.gather(ending)
        await sink.expect("ended")

        # The dry-queue end consumed the intent instead of banking it.
        assert session.snapshot().paused is False
        assert await session.enqueue(entry(2))
        await sink.expect("started")
        assert session.snapshot().paused is False
    finally:
        release_cleanup.set()
        await session.close()


@pytest.mark.asyncio
async def test_scoped_skip_accepts_the_seek_replacement_of_the_same_song():
    """Seek rebuffers reuse the song identity: the same click still skips it."""
    session, voice, resolver, factory, sink = setup()
    try:
        assert await session.enqueue(entry(1))
        assert await session.enqueue(entry(2))
        await sink.expect("started")
        shown = session.snapshot().current

        assert await session.seek(5)
        await sink.expect("started")
        replacement = session.snapshot().current
        assert replacement.entry_id != shown.entry_id
        assert replacement.replaces_entry_id == shown.entry_id

        assert await session.skip(entry_id=shown.entry_id) is True
        await sink.expect("started")
        assert session.snapshot().current.entry_id == "2"
        assert session.snapshot().queued == ()
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_fifo_pause_resume_and_threaded_duplicate_end():
    session, voice, resolver, factory, sink = setup()
    assert await session.enqueue(entry(1))
    assert await session.enqueue(entry(2))
    await sink.expect("started")
    assert session.snapshot().current.entry_id == "1"
    assert await session.set_paused(True)
    assert session.snapshot().paused and voice.paused
    assert await session.set_paused(False)
    old_callback = voice.callbacks[0]
    await asyncio.to_thread(old_callback, None)
    old_callback(None)
    await sink.expect("started")
    assert session.snapshot().current.entry_id == "2"
    assert factory.sources[0].cleanups == 1
    voice.callbacks[-1](None)
    await sink.expect("ended")
    assert session.snapshot().current is None
    assert len(sink.ended) == 1
    assert [ref.identifier for ref in resolver.calls] == ["1", "2"]
    await session.close()


@pytest.mark.asyncio
async def test_simultaneous_enqueue_capacity_and_detached_snapshot():
    session, _voice, resolver, _factory, sink = setup(queue_capacity=2)
    results = await asyncio.gather(
        *(session.enqueue(entry(i), start_if_idle=False) for i in range(1, 6))
    )
    assert results == [True, True, False, False, False]
    snapshot = session.snapshot()
    assert [item.entry_id for item in snapshot.queued] == ["1", "2"]
    assert not resolver.calls
    await session.stop()
    assert len(snapshot.queued) == 2
    assert not session.snapshot().queued
    assert not sink.ended
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["skip", "stop", "close"])
async def test_cancel_resolving_and_no_stale_play(operation):
    session, voice, resolver, _factory, sink = setup()
    resolver.gate = asyncio.Event()
    await session.enqueue(entry())
    await resolver.entered.wait()
    assert session.snapshot().current.entry_id == "1"
    await getattr(session, operation)()
    resolver.gate.set()
    assert not voice.played
    assert session.snapshot().current is None
    assert len(sink.ended) == (1 if operation == "skip" else 0)
    await session.close()
    assert not await session.enqueue(entry(2))
    assert voice.disconnects == 1


@pytest.mark.asyncio
async def test_cancel_creation_waits_for_cleanup_before_next_source():
    session, voice, _resolver, factory, sink = setup()
    factory.gate = asyncio.Event()
    await session.enqueue(entry())
    await session.enqueue(entry(2))
    await factory.entered.wait()
    skipping = asyncio.create_task(session.skip())
    await asyncio.sleep(0)
    factory.gate.set()
    assert await skipping
    await sink.expect("started")
    assert session.snapshot().current.entry_id == "2"
    assert factory.sources[0].cleanups == 1
    assert len(voice.played) == 1
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_meta", [True, False])
async def test_retry_fallback_effective_metadata(with_meta):
    session, _voice, resolver, _factory, sink = setup()
    resolver.fail.add(SourceKind.TIDAL)
    fallback = SourceReference(SourceKind.YOUTUBE, "dQw4w9WgXcQ")
    metadata = {
        **entry().meta,
        "title": "Video title",
        "artist": "Channel",
        "share_url": "https://youtube.com/watch?v=dQw4w9WgXcQ",
    }
    queued = replace(
        entry(), fallback=fallback, fallback_meta=metadata if with_meta else None
    )
    await session.enqueue(queued)
    await sink.expect("started")
    effective = sink.started[0]
    assert effective.entry_id == queued.entry_id
    assert effective.primary == fallback
    assert effective.meta["source"] == "youtube"
    assert effective.meta["quality"] == "YouTube"
    assert effective.meta["track_id"] is None
    assert effective.meta["audio_resolution"] is None
    assert effective.meta["title"] == ("Video title" if with_meta else "YouTube video")
    assert [ref.kind for ref in resolver.calls] == [
        SourceKind.TIDAL,
        SourceKind.TIDAL,
        SourceKind.YOUTUBE,
    ]
    await session.close()


@pytest.mark.asyncio
async def test_three_failed_entries_halt_queue_and_user_enqueue_resumes():
    session, _voice, resolver, _factory, sink = setup()
    resolver.fail.add(SourceKind.TIDAL)
    for i in range(1, 6):
        await session.enqueue(entry(i))
    for _ in range(3):
        await sink.expect("failed")
    assert [item.entry_id for item in session.snapshot().queued] == ["4", "5"]
    assert not sink.ended
    resolver.fail.clear()
    await session.enqueue(entry(6))
    await sink.expect("started")
    assert session.snapshot().current.entry_id == "4"
    await session.close()


@pytest.mark.asyncio
async def test_reentrant_failing_sink_does_not_wedge_or_leak(caplog):
    session, voice, _resolver, _factory, sink = setup()

    async def reenter():
        assert session.snapshot().current is not None
        if len(sink.started) == 1:
            await session.enqueue(entry(2))

    sink.reenter = reenter
    sink.raise_error = True
    await session.enqueue(entry())
    await sink.expect("started")
    voice.callbacks[0](RuntimeError("private signed URL"))
    await sink.expect("failed")
    await sink.expect("started")
    assert session.snapshot().current.entry_id == "2"
    assert "private signed URL" not in caplog.text
    await session.close()


@pytest.mark.asyncio
async def test_replacement_client_is_never_stopped_or_disconnected():
    session, voice, _resolver, factory, sink = setup()
    await session.enqueue(entry())
    await sink.expect("started")
    foreign = Voice()
    voice.guild.voice_client = foreign
    await session.close()
    assert voice.stops == voice.disconnects == 0
    assert foreign.stops == foreign.disconnects == 0
    assert factory.sources[0].cleanups == 1


@pytest.mark.asyncio
async def test_disconnected_client_fails_safely():
    session, voice, _resolver, _factory, sink = setup()
    voice.connected = False
    await session.enqueue(entry())
    await sink.expect("failed")
    assert not voice.played
    await session.close()


@pytest.mark.asyncio
async def test_stale_callback_after_successor_started_cannot_end_new_track():
    session, voice, _resolver, _factory, sink = setup()
    await session.enqueue(entry())
    await session.enqueue(entry(2))
    await sink.expect("started")
    old_after = voice.callbacks[0]
    old_after(None)
    await sink.expect("started")
    assert session.snapshot().current.entry_id == "2"
    assert not sink.ended
    old_after(RuntimeError("stale error"))
    voice.callbacks[-1](None)
    await sink.expect("ended")
    await session.close()


@pytest.mark.asyncio
async def test_queue_end_sink_can_enqueue_autoplay():
    session, voice, _resolver, _factory, sink = setup()

    async def ended(guild_id, previous):
        await sink.events.put("ended")
        await session.enqueue(entry(2))

    sink.queue_ended = ended
    await session.enqueue(entry())
    await sink.expect("started")
    voice.callbacks[0](None)
    await sink.expect("ended")
    await sink.expect("started")
    assert session.snapshot().current.entry_id == "2"
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stop", "skip"])
async def test_immediate_close_preserves_cleanup_of_unstarted_successor(operation):
    session, voice, _resolver, factory, _sink = setup()
    factory.gate = asyncio.Event()
    await session.enqueue(entry())
    await asyncio.wait_for(factory.entered.wait(), timeout=1)
    interrupted = asyncio.create_task(getattr(session, operation)())
    closing = asyncio.create_task(session.close())
    try:
        # No yield between interrupt and close: the restart coroutine has not
        # entered its try/finally when close cancels it.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(closing), timeout=0.02)
        assert voice.disconnects == 0
    finally:
        factory.gate.set()
        await asyncio.gather(interrupted, closing)
    assert session.closed
    assert voice.disconnects == 1
    assert not voice.played
    assert len(factory.sources) == 1
    assert factory.sources[0].cleanups == 1


@pytest.mark.asyncio
async def test_concurrent_stop_skip_close_drain_pending_creation():
    session, voice, _resolver, factory, _sink = setup()
    factory.gate = asyncio.Event()
    await session.enqueue(entry())
    await factory.entered.wait()
    skip = asyncio.create_task(session.skip())
    await asyncio.sleep(0)
    stop = asyncio.create_task(session.stop())
    await asyncio.sleep(0)
    close = asyncio.create_task(session.close())
    await asyncio.sleep(0)
    factory.gate.set()
    await asyncio.gather(skip, stop, close)
    assert not voice.played
    assert len(factory.sources) == 1
    assert factory.sources[0].cleanups == 1
    assert session.closed


@pytest.mark.asyncio
async def test_failed_disconnect_is_sanitized_and_retryable():
    session, voice, _resolver, _factory, _sink = setup()

    async def fail(*, force=False):
        raise RuntimeError("private signed URL")

    voice.disconnect = fail
    with pytest.raises(PlaybackUnavailable) as caught:
        await session.close()
    assert "private signed URL" not in str(caught.value)
    assert caught.value.__context__ is None
    voice.disconnect = Voice.disconnect.__get__(voice)
    await session.close()
    assert voice.disconnects == 1


def test_snapshot_tolerates_a_client_without_a_cached_channel():
    session, voice, _resolver, _factory, _sink = setup()
    voice.channel = None
    assert session.snapshot().channel_id is None


def test_snapshot_tolerates_a_client_detached_from_its_guild():
    session, voice, _resolver, _factory, _sink = setup()
    voice.guild = None
    assert session.snapshot().channel_id is None


@pytest.mark.asyncio
async def test_stop_without_queue_clear_retains_repeat_mode():
    session, _voice, _resolver, _factory, _sink = setup()
    try:
        await session.set_repeat("queue")
        await session.stop(clear_queue=False)
        assert session.snapshot().repeat == "queue"
        await session.stop()
        assert session.snapshot().repeat == "off"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_double_cancellation_retains_and_consumes_blocked_cleanup():
    loop = asyncio.get_running_loop()
    release, finished, cleaning = threading.Event(), threading.Event(), asyncio.Event()

    class BlockingSource(Source):
        def cleanup(self):
            try:
                loop.call_soon_threadsafe(cleaning.set)
            except RuntimeError:
                return  # Collected after the loop closed; nothing left to signal.
            assert release.wait(timeout=5)
            finished.set()

    session, _voice, _resolver, factory, sink = setup()

    async def create(resolved):
        source = BlockingSource()
        factory.sources.append(source)
        return source

    factory.create = create
    try:
        await session.enqueue(entry())
        await sink.expect("started")
        runner = session._runner
        runner.cancel()
        await asyncio.wait_for(cleaning.wait(), 2)
        runner.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        runner.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert runner.done() and runner.cancelled()
        assert len(session._retained_tasks) == 1
    finally:
        release.set()
    for _ in range(200):
        if not session._retained_tasks:
            break
        await asyncio.sleep(0.01)
    assert finished.is_set()
    assert not session._retained_tasks
    await session.close()
