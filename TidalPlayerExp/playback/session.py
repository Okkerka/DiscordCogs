"""One serial, cancellation-safe native voice playback worker per guild."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import secrets
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, Protocol, cast

import discord

from ..domain.models import TrackMeta
from ._tasks import retain_task, shield_and_retain
from .telemetry import PlaybackTelemetry, track_optional
from .errors import PlaybackUnavailable, SourceResolutionError
from .ffmpeg import AudioSourceFactory
from .interfaces import PlaybackEventSink, SourceLeases, SourceResolver
from .models import PlaybackEntry, PlaybackSnapshot, SourceKind

log = logging.getLogger(__name__)


class VoiceGuild(Protocol):
    @property
    def voice_client(self) -> object | None: ...


class VoiceChannel(Protocol):
    @property
    def id(self) -> int: ...


class SessionVoiceClient(Protocol):
    """Only the voice operations and ownership identity needed by a session."""

    @property
    def guild(self) -> VoiceGuild: ...

    @property
    def channel(self) -> VoiceChannel: ...

    def is_connected(self) -> bool: ...

    def play(
        self, source: discord.AudioSource, *, after: Callable[[Exception | None], None]
    ) -> None: ...

    def stop(self) -> None: ...

    def pause(self) -> None: ...

    def resume(self) -> None: ...

    async def disconnect(self, *, force: bool = False) -> None: ...


class _OwnedAudio(discord.AudioSource):
    """Serialize Discord's cleanup with our off-loop cleanup and run it once."""

    def __init__(self, audio: discord.AudioSource) -> None:
        self._audio = audio
        self._cleanup_lock = threading.Lock()
        self._cleaned = False

    def read(self) -> bytes:
        return self._audio.read()

    @property
    def is_cleaned(self) -> bool:
        return self._cleaned

    def is_opus(self) -> bool:
        return self._audio.is_opus()

    def cleanup(self) -> None:
        with self._cleanup_lock:
            if not self._cleaned:
                self._cleaned = True
                try:
                    self._audio.cleanup()
                except Exception as error:  # noqa: BLE001 - cleanup must never expose source details
                    log.warning("Audio cleanup failed (%s)", type(error).__name__)


class NativePlaybackSession:
    """Own an exact voice client and resolve queued tracks just before playing."""

    def __init__(
        self,
        guild_id: int,
        voice_client: SessionVoiceClient,
        resolver: SourceResolver,
        source_factory: AudioSourceFactory,
        sink: PlaybackEventSink,
        *,
        queue_capacity: int = 1000,
        resolve_timeout: float = 30.0,
        create_timeout: float = 45.0,
        disconnect_timeout: float = 10.0,
        sink_timeout: float = 10.0,
        telemetry: PlaybackTelemetry | None = None,
    ) -> None:
        if queue_capacity < 1:
            raise ValueError("Queue capacity must be positive")
        if min(resolve_timeout, create_timeout, disconnect_timeout, sink_timeout) <= 0:
            raise ValueError("Session deadlines must be positive")
        self._guild_id = guild_id
        self._voice_client = voice_client
        self._resolver = resolver
        self._source_leases = resolver if isinstance(resolver, SourceLeases) else None
        self._factory = source_factory
        self._sink = sink
        self._capacity = queue_capacity
        self._resolve_timeout = resolve_timeout
        self._create_timeout = create_timeout
        self._disconnect_timeout = disconnect_timeout
        self._sink_timeout = sink_timeout
        self._lock = asyncio.Lock()
        self._queue: deque[PlaybackEntry] = deque()
        # `snapshot()` is called several times per command; rebuilding the
        # tuple each time copies the whole queue. Mutators invalidate this.
        self._queue_cache: tuple[PlaybackEntry, ...] | None = None
        self._current: PlaybackEntry | None = None
        self._source: _OwnedAudio | None = None
        self._paused = False
        self._generation = 0
        self._closed = False
        self._running = False
        self._failures = 0
        self._volume = 100
        self._repeat = "off"
        self._next_entry: PlaybackEntry | None = None
        self._pause_on_start = False
        self._started_at: float | None = None
        self._paused_at: float | None = None
        self._runner: asyncio.Task[None] | None = None
        self._cleanup_barrier: asyncio.Future[list[object]] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._retained_tasks: set[asyncio.Task[None]] = set()
        self._prefetched: tuple[str, Any] | None = None
        self._prefetch_task: asyncio.Task[None] | None = None
        self._prefetch_target_id: str | None = None
        self._telemetry = telemetry

    @property
    def guild_id(self) -> int:
        return self._guild_id

    @property
    def voice_client(self) -> SessionVoiceClient:
        return self._voice_client

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def channel_id(self) -> int | None:
        channel = getattr(self._voice_client, "channel", None) if self._owned() else None
        return getattr(channel, "id", None)

    @property
    def current_entry(self) -> PlaybackEntry | None:
        return self._current

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def queue_len(self) -> int:
        return len(self._queue)

    def peek_next(self) -> PlaybackEntry | None:
        return self._queue[0] if self._queue else None

    def snapshot(self) -> PlaybackSnapshot:
        """Return detached immutable state; all mutations occur on the event loop."""
        # A cached channel can be momentarily absent while a move re-identifies.
        channel = getattr(self._voice_client, "channel", None) if self._owned() else None
        channel_id = getattr(channel, "id", None)
        queue = self._queue_cache
        if queue is None:
            queue = self._queue_cache = tuple(self._queue)
        return PlaybackSnapshot(
            self._current, queue, self._paused, channel_id,
            self._volume, self._repeat, self._position(), self._failures >= 3 and not self._running,
        )

    def _position(self) -> float:
        if self._current is None:
            return 0.0
        paused_at = self._paused_at if self._paused_at is not None else time.monotonic()
        elapsed = 0.0 if self._started_at is None else paused_at - self._started_at
        position = self._current.start_time + elapsed
        duration = self._current.meta["duration"]
        if duration > 0:
            # After the track-end callback the runner still awaits the old
            # source's cleanup thread before the completion block resets the
            # timers: a finished track must not report a growing position.
            position = min(position, float(duration))
        return max(0.0, position)

    def _owned(self) -> bool:
        # A voice client can be detached from its guild during teardown.
        guild = getattr(self._voice_client, "guild", None)
        return guild is not None and guild.voice_client is self._voice_client

    async def enqueue(
        self, entry: PlaybackEntry, *, start_if_idle: bool = True, next_up: bool = False
    ) -> bool:
        """Admit one waiting entry promptly without awaiting media preparation."""
        async with self._lock:
            if self._closed or len(self._queue) >= self._capacity:
                return False
            if self._source_leases is not None:
                self._source_leases.retain(entry.primary)
            if next_up:
                self._queue.appendleft(entry)
            else:
                self._queue.append(entry)
            self._queue_cache = None
            self._failures = 0
            if start_if_idle:
                self._running = True
                if self._runner is None or self._runner.done():
                    self._runner = asyncio.create_task(self._run())
            self._sync_prefetch_locked()
            return True

    async def remove(self, index: int) -> PlaybackEntry | None:
        """Remove a one-based waiting position, never the current track."""
        async with self._lock:
            if self._closed or isinstance(index, bool) or not isinstance(index, int) or not 1 <= index <= len(self._queue):
                return None
            removed = self._queue[index - 1]
            del self._queue[index - 1]
            self._queue_cache = None
            self._release_entry(removed)
            self._sync_prefetch_locked()
            return removed

    def _release_entry(self, entry: PlaybackEntry | None) -> None:
        if entry is not None and self._source_leases is not None:
            self._source_leases.release(entry.primary)

    def _clear_queue(self) -> None:
        for entry in self._queue:
            self._release_entry(entry)
        self._queue.clear()
        self._queue_cache = None

    async def clear_queue(self) -> int:
        """Clear waiting tracks without interrupting current audio."""
        async with self._lock:
            count = len(self._queue)
            self._clear_queue()
            self._sync_prefetch_locked()
            return count

    async def move(self, index: int, destination: int) -> bool:
        """Move between one-based waiting positions atomically."""
        async with self._lock:
            if self._closed or any(isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= len(self._queue) for value in (index, destination)):
                return False
            moved = self._queue[index - 1]
            del self._queue[index - 1]
            self._queue.insert(destination - 1, moved)
            self._queue_cache = None
            self._sync_prefetch_locked()
            return True

    async def shuffle_queue(self) -> bool:
        """Shuffle waiting tracks, leaving playback untouched."""
        async with self._lock:
            if self._closed or len(self._queue) < 2:
                return False
            items = list(self._queue)
            random.shuffle(items)
            self._queue = deque(items)
            self._queue_cache = None
            self._sync_prefetch_locked()
            return True

    async def set_repeat(self, mode: str) -> None:
        """Repeat successful tracks only; skips and failures never repeat."""
        if mode not in {"off", "track", "queue"}:
            raise ValueError("Repeat must be off, track, or queue")
        async with self._lock:
            self._repeat = mode
            self._sync_prefetch_locked()

    async def resume_queue(self) -> bool:
        """Explicitly retry waiting tracks after the repeated-failure guard halted."""
        async with self._lock:
            if self._closed or self._running or self._current is not None or not self._queue:
                return False
            self._failures = 0
            self._running = True
            if self._runner is None or self._runner.done():
                self._runner = asyncio.create_task(self._restart(self._cleanup_barrier, None))
            return True

    def _replace_current(self, position: float) -> Awaitable[object] | None:
        """Called under the state lock; the predecessor retains source cleanup."""
        assert self._current is not None
        current, paused = self._current, self._paused
        self._interrupt(preserve_reference=True)
        self._next_entry = replace(
            current, entry_id=secrets.token_hex(12), start_time=position,
            replaces_entry_id=current.entry_id,
        )
        self._pause_on_start = paused
        self._paused = paused
        self._paused_at = time.monotonic() if paused else None
        self._running = True
        self._runner = asyncio.create_task(self._restart(self._cleanup_barrier, None))
        return self._cleanup_barrier

    async def seek(self, seconds: float) -> bool:
        """Restart the same finite track at an absolute offset, preserving its queue."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
            return False
        if self._telemetry is not None:
            self._telemetry.incr("playback_op", "seek")
        with track_optional(self._telemetry, "playback_op", "seek"):
            async with self._lock:
                if self._closed or self._current is None or not 0 <= seconds < self._current.meta["duration"]:
                    return False
                previous = self._runner
                barrier = self._replace_current(float(seconds))
            # A sink can reenter seek from the worker itself; mirror skip and return
            # so the old worker can unwind instead of awaiting its own cleanup.
            if previous is not asyncio.current_task():
                await self._wait_predecessor(barrier)
            return True

    async def set_volume(self, percent: int) -> None:
        """Set 0–150 percent gain, rebuffering current audio at its existing position."""
        if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 150:
            raise ValueError("Volume must be between 0 and 150")
        async with self._lock:
            if self._closed:
                raise PlaybackUnavailable()
            if percent == self._volume:
                return
            self._volume = percent
            barrier = None
            previous = None
            if self._current is not None:
                # Rebuffer at the position the listener is hearing, even when
                # the track length is unknown: restarting at zero would replay
                # the song from the beginning on every volume change.
                pos = self._position()
                duration = self._current.meta["duration"]
                if duration > 0 and pos >= duration:
                    pos = max(0.0, float(duration) - 0.5)
                previous = self._runner
                barrier = self._replace_current(pos)
        if previous is not asyncio.current_task():
            await self._wait_predecessor(barrier)

    async def set_paused(self, paused: bool) -> bool:
        """Pause or resume the active track, surviving rebuffer windows."""
        async with self._lock:
            if self._closed or not self._owned():
                return False
            if self._current is None and self._source is None:
                return False
            if self._current is None or self._source is None:
                if not self._running:
                    # The queue ran dry: nothing is coming that could honor
                    # the click, so the honest answer is "nothing to pause".
                    return False
                # Rebuffering or source teardown (seek/volume/cleanup): record
                # the intent so a waiting replacement source starts in the
                # requested state instead of dropping or inverting the click.
                self._pause_on_start = paused
                self._paused = paused
                self._paused_at = time.monotonic() if paused else None
                return True
            try:
                if paused:
                    self._voice_client.pause()
                    if not self._paused:
                        self._paused_at = time.monotonic()
                else:
                    self._voice_client.resume()
                    if self._paused_at is not None and self._started_at is not None:
                        self._started_at += time.monotonic() - self._paused_at
                    self._paused_at = None
            except Exception as error:  # noqa: BLE001 - voice boundary may raise arbitrary errors
                log.warning("Voice pause failed (%s)", type(error).__name__)
                return False
            self._paused = paused
            self._sync_prefetch_locked()
            return True

    def _interrupt(self, *, preserve_reference: bool = False) -> asyncio.Task[None] | None:
        """Invalidate callbacks under the state lock; the old worker owns cleanup."""
        self._generation += 1
        self._paused = False
        previous = self._runner
        if (
            previous is not None
            and previous is not asyncio.current_task()
            and not previous.done()
        ):
            previous.cancel()
        if self._source is not None and self._owned():
            try:
                self._voice_client.stop()
            except Exception as error:  # noqa: BLE001 - still clean the owned source on stop failure
                log.warning("Voice stop failed (%s)", type(error).__name__)
        if not preserve_reference:
            self._release_entry(self._current)
            self._release_entry(self._next_entry)
        self._cancel_prefetch()
        self._prefetched = None
        self._current = None
        self._next_entry = None
        self._pause_on_start = False
        self._started_at = self._paused_at = None
        # Register the dependency now, not inside the successor coroutine: a
        # successor can be cancelled before its first instruction executes.
        # Finished predecessors contribute nothing, and keeping every done
        # gather in the chain would retain one level per track for the whole
        # session; only still-running work may be awaited.
        pending: list[Awaitable[object]] = []
        for dependence in (self._cleanup_barrier, previous):
            if dependence is not None and not dependence.done():
                pending.append(dependence)
        self._cleanup_barrier = asyncio.gather(*pending, return_exceptions=True)
        return previous

    async def _restart(
        self, previous: Awaitable[object] | None, ended: PlaybackEntry | None
    ) -> None:
        try:
            await self._wait_predecessor(previous)
        except asyncio.CancelledError:
            # A later stop/close cancels this successor, but it must preserve
            # the cleanup barrier for every earlier worker in the chain.
            await self._wait_predecessor(previous)
            raise
        await self._run(ended)

    async def skip(self, entry_id: str | None = None) -> bool:
        """Cancel the current preparation/playback and advance once after cleanup.

        With ``entry_id`` the request is scoped to the entry the caller showed
        or announced: a current track that was already replaced (a natural
        boundary or another skip) reports False instead of discarding a track
        nobody asked to skip. A seek or rebuffer replacement of the same song
        still counts, so misses never strand the panel's own click.
        """
        if self._telemetry is not None:
            self._telemetry.incr("playback_op", "skip")
        with track_optional(self._telemetry, "playback_op", "skip"):
            async with self._lock:
                if self._closed:
                    return False
                if self._current is None:
                    # Inside a rebuffer window the replacement is parked before it
                    # starts: a click naming the replaced song still means skip,
                    # dropping the parked song instead of no-oping the click.
                    pending = self._next_entry
                    if pending is None:
                        return False
                    if entry_id is not None and entry_id not in (pending.entry_id, pending.replaces_entry_id):
                        return False
                    self._next_entry = None
                    self._release_entry(pending)
                    # The dropped song takes the recorded seek intent with it.
                    self._pause_on_start = False
                    self._paused = False
                    self._paused_at = None
                    if not self._queue:
                        previous = self._runner
                        if previous is not None and previous is not asyncio.current_task() and not previous.done():
                            previous.cancel()
                        deps: list[Awaitable[object]] = []
                        for dep in (self._cleanup_barrier, previous):
                            if dep is not None and not dep.done():
                                deps.append(dep)
                        barrier = asyncio.gather(*deps, return_exceptions=True) if deps else None
                        self._cleanup_barrier = barrier
                        self._running = True
                        self._runner = asyncio.create_task(
                            self._restart(barrier, pending)
                        )
                        return True
                    # Dropping the parked replacement must not strand the tracks
                    # already waiting (repeat hand-off can leave a live worker
                    # parked with a non-empty queue). Keep it running, or start a
                    # successor if the worker has already unwound.
                    self._running = True
                    if self._runner is None or self._runner.done():
                        self._runner = asyncio.create_task(
                            self._restart(self._cleanup_barrier, None)
                        )
                    return True
                if entry_id is not None and (
                    self._current.entry_id != entry_id
                    and self._current.replaces_entry_id != entry_id
                ):
                    return False
                ended = self._current
                previous = self._interrupt()
                barrier = self._cleanup_barrier
                self._running = True
                self._runner = asyncio.create_task(self._restart(barrier, ended))
            # A sink can reenter skip from the worker itself. It must return so that
            # the old worker can unwind and let its successor run.
            if previous is not asyncio.current_task():
                await self._wait_predecessor(barrier)
                await asyncio.sleep(0)
            return True

    @staticmethod
    async def _wait_predecessor(previous: Awaitable[object] | None) -> None:
        if previous is None or previous is asyncio.current_task():
            # A re-entrant sink call (seek/set_volume/skip from the worker) must
            # return so the old worker can unwind; awaiting our own task would
            # deadlock until the session is closed.
            return
        await asyncio.shield(asyncio.gather(previous, return_exceptions=True))

    async def stop(self, *, clear_queue: bool = True) -> None:
        """Stop without queue-end events and optionally retain waiting entries.

        Retaining the queue also retains the session's playback preferences and
        halt state; only a stop that discards the queue resets them.
        """
        if self._telemetry is not None:
            self._telemetry.incr("playback_op", "stop")
        with track_optional(self._telemetry, "playback_op", "stop"):
            async with self._lock:
                if clear_queue:
                    self._clear_queue()
                    self._repeat = "off"
                    self._failures = 0
                self._running = False
                previous = self._interrupt()
                barrier = self._cleanup_barrier
                self._runner = asyncio.create_task(self._restart(barrier, None))
            if previous is not asyncio.current_task():
                await self._wait_predecessor(barrier)

    async def close(self, *, only_if_idle: bool = False) -> bool:
        """Idempotently stop and disconnect only while the client is still owned.

        With ``only_if_idle`` the decision is taken under the session lock, so
        a track that arrived after the caller's snapshot keeps its playback
        instead of being discarded by a stale idle decision.
        """
        for _ in range(2):
            async with self._lock:
                if only_if_idle and not self._idle():
                    return False
                if self._close_task is None or (
                    self._close_task.done()
                    and (self._close_task.cancelled() or self._close_task.exception() is not None)
                ):
                    self._closed = True
                    self._running = False
                    self._clear_queue()
                    previous = self._interrupt()
                    self._close_task = asyncio.create_task(self._finish_close(self._cleanup_barrier))
                else:
                    previous = self._runner
                close_task = self._close_task
            if previous is asyncio.current_task():
                return True
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if not close_task.cancelled() or (current_task is not None and current_task.cancelling() > 0):
                    raise
                # The stored task died cancelled (never requested by this
                # caller); build a fresh one instead of surfacing a phantom
                # cancellation that would poison every later close().
                continue
            return True
        raise PlaybackUnavailable()

    def _idle(self) -> bool:
        """Whether the session holds no playback and may be closed.

        A halted queue never advances on its own, so it counts as idle: a
        voice connection must not be held open for it past the idle timeout.
        """
        if self._current is not None or self._next_entry is not None:
            return False
        if not self._queue:
            return True
        return self._failures >= 3 and not self._running

    async def _finish_close(self, previous: Awaitable[object] | None) -> None:
        self._cancel_prefetch()
        self._prefetched = None
        await self._wait_predecessor(previous)
        while self._retained_tasks:
            await asyncio.gather(*tuple(self._retained_tasks), return_exceptions=True)
        failed = False
        if self._owned():
            try:
                await asyncio.wait_for(
                    self._voice_client.disconnect(force=True), self._disconnect_timeout
                )
            except Exception as error:  # noqa: BLE001 - shutdown must remain bounded and redacted
                log.warning("Voice disconnect failed (%s)", type(error).__name__)
                failed = True
        if failed:
            raise PlaybackUnavailable()

    def _retain_background_task(self, task: asyncio.Task[None]) -> None:
        """Keep and consume a bounded task whose waiter was cancelled twice."""
        retain_task(self._retained_tasks, task)

    async def _notify(
        self, event: str, entry: PlaybackEntry | None, generation: int
    ) -> None:
        if self._closed or self._generation != generation:
            return
        try:
            async with asyncio.timeout(self._sink_timeout):
                if event == "started" and entry is not None:
                    await self._sink.track_started(self._guild_id, entry)
                elif event == "failed" and entry is not None:
                    await self._sink.track_failed(
                        self._guild_id, entry, "Playback failed"
                    )
                elif event == "ended":
                    await self._sink.queue_ended(self._guild_id, entry)
        except Exception as error:  # noqa: BLE001 - user-facing notifications cannot wedge playback
            log.warning("Playback notification failed (%s)", type(error).__name__)

    @staticmethod
    def _fallback_entry(entry: PlaybackEntry) -> PlaybackEntry:
        assert entry.fallback is not None
        if entry.fallback_meta is not None:
            metadata = dict(entry.fallback_meta)
        else:
            is_youtube = entry.fallback.kind is SourceKind.YOUTUBE
            fallback_label = "YouTube" if is_youtube else entry.fallback.kind.value.title()
            metadata = {
                "title": f"{fallback_label} video" if is_youtube else fallback_label,
                "artist": fallback_label,
                "album": None,
                "duration": 0,
                "image": None,
                "share_url": (
                    f"https://www.youtube.com/watch?v={entry.fallback.identifier}"
                    if is_youtube else None
                ),
            }
        metadata.update(
            source=entry.fallback.kind.value,
            quality="YouTube" if entry.fallback.kind is SourceKind.YOUTUBE else entry.fallback.kind.value.title(),
            track_id=None,
            audio_resolution=None,
        )
        return replace(
            entry,
            primary=entry.fallback,
            fallback=None,
            fallback_meta=None,
            meta=cast(TrackMeta, metadata),
        )

    async def _create(
        self, entry: PlaybackEntry, *, reuse_prefetch: bool = True
    ) -> tuple[PlaybackEntry, _OwnedAudio]:
        resolved = None
        if reuse_prefetch and self._prefetched is not None and self._prefetched[0] == entry.entry_id:
            resolved = self._prefetched[1]
            self._prefetched = None
            if self._telemetry is not None:
                self._telemetry.incr("prefetch", "hit")
        if resolved is None:
            if self._telemetry is not None:
                self._telemetry.incr("prefetch", "miss")
            with track_optional(self._telemetry, "resolve", entry.primary.kind.value):
                resolved = await asyncio.wait_for(
                    self._resolver.resolve(entry.primary), self._resolve_timeout
                )
        resolved = replace(resolved, start_time=entry.start_time, volume=self._volume)
        if resolved.start_delay > 0:
            # YouTube withholds ad-bearing media URLs until the pre-roll
            # window elapses; opening the source earlier returns HTTP 403.
            if self._telemetry is not None:
                self._telemetry.incr("playback", "start_delay_waits")
            with track_optional(self._telemetry, "youtube_start_delay", entry.primary.kind.value):
                await asyncio.sleep(resolved.start_delay)
        # Flat playlist/API metadata can omit duration. Publish the actual
        # resolved duration without mutating the queue entry or known values.
        if entry.meta["duration"] <= 0 and resolved.duration is not None:
            entry = replace(entry, meta={**entry.meta, "duration": resolved.duration})
        # Shield creation so cancellation cannot leave the factory constructing
        # an unaccounted source while the successor starts another one.
        creation = asyncio.create_task(
            asyncio.wait_for(self._factory.create(resolved), self._create_timeout)
        )
        try:
            with track_optional(self._telemetry, "ffmpeg_create", entry.primary.kind.value):
                audio = await asyncio.shield(creation)
        except asyncio.CancelledError:
            try:
                audio = await asyncio.shield(creation)
            except asyncio.CancelledError:
                # A second cancellation must not abandon a shielded creation:
                # when it eventually finishes, its source has to be cleaned.
                # `_reap_creation` is a coroutine, so it must be wrapped in a
                # task before being retained.
                self._retain_background_task(
                    asyncio.create_task(self._reap_creation(creation))
                )
                raise
            except Exception as error:  # noqa: BLE001 - factory owns failed creation cleanup
                log.warning(
                    "Cancelled source creation failed (%s)", type(error).__name__
                )
            else:
                await asyncio.to_thread(_OwnedAudio(audio).cleanup)
            raise
        duration = getattr(audio, "duration", None)
        if entry.meta["duration"] <= 0 and type(duration) is int and duration > 0:
            entry = replace(entry, meta={**entry.meta, "duration": duration})
        return entry, _OwnedAudio(audio)

    async def _reap_creation(self, creation: asyncio.Task[Any]) -> None:
        """Await an orphaned shielded creation and clean any source it produced."""
        try:
            audio = await creation
        except Exception as error:  # noqa: BLE001 - failed creation owns cleanup
            log.warning("Orphaned source creation failed (%s)", type(error).__name__)
        else:
            await asyncio.to_thread(_OwnedAudio(audio).cleanup)

    def _cancel_prefetch(self) -> None:
        task = self._prefetch_task
        self._prefetch_task = None
        self._prefetch_target_id = None
        if task is not None and not task.done():
            task.cancel()

    def _sync_prefetch_locked(self) -> None:
        """Keep speculative prefetch aligned with the queue head, repeat, and pause state."""
        head_id = self._queue[0].entry_id if self._queue else None
        if self._prefetched is not None and (
            head_id is None or self._prefetched[0] != head_id or self._repeat == "track"
        ):
            self._prefetched = None
        if (
            head_id is None
            or self._repeat == "track"
            or self._current is None
            or self._source is None
            or self._paused
        ):
            self._cancel_prefetch()
            return
        self._schedule_prefetch(self._current)

    def _schedule_prefetch(self, current: PlaybackEntry) -> None:
        if self._closed or self._paused or not self._queue or self._repeat == "track":
            self._cancel_prefetch()
            return
        target = self._queue[0]
        if self._prefetched is not None and self._prefetched[0] == target.entry_id:
            self._cancel_prefetch()
            return
        if (
            self._prefetch_task is not None
            and not self._prefetch_task.done()
            and self._prefetch_target_id == target.entry_id
        ):
            return
        self._cancel_prefetch()
        duration = current.meta["duration"]
        if duration <= 0:
            return
        remaining = float(duration) - self._position()
        if remaining <= 4.0:
            return
        delay = max(0.0, remaining - 15.0)
        self._prefetch_target_id = target.entry_id
        self._prefetch_task = asyncio.create_task(self._prefetch_next(target, delay))

    async def _prefetch_next(self, target: PlaybackEntry, delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            if self._closed or not self._queue or self._queue[0].entry_id != target.entry_id:
                return
            resolved = await asyncio.wait_for(
                self._resolver.resolve(target.primary), self._resolve_timeout
            )
            if (
                not self._closed
                and not self._paused
                and self._repeat != "track"
                and self._queue
                and self._queue[0].entry_id == target.entry_id
            ):
                self._prefetched = (target.entry_id, resolved)
                if self._telemetry is not None:
                    self._telemetry.incr("prefetch", "stored")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - speculative prefetch must never disrupt playback
            if self._telemetry is not None:
                self._telemetry.incr("prefetch", "failed")
                self._telemetry.record_event("prefetch", "failed", outcome="error", detail=target.primary.kind.value)
            return
        finally:
            if self._prefetch_task is asyncio.current_task():
                self._prefetch_task = None
                self._prefetch_target_id = None

    async def _prepare(
        self, entry: PlaybackEntry
    ) -> tuple[PlaybackEntry, _OwnedAudio] | None:
        with track_optional(self._telemetry, "track_prepare", entry.primary.kind.value):
            had_prefetched = (
                self._prefetched is not None and self._prefetched[0] == entry.entry_id
            )
            # First attempt may reuse a prefetched ResolvedSource; second attempt forces fresh resolve.
            for attempt_idx in range(2):
                try:
                    if not self._owned() or not self._voice_client.is_connected():
                        return None
                    return await self._create(entry, reuse_prefetch=(attempt_idx == 0))
                except SourceResolutionError as error:
                    log.warning("Playback preparation failed (%s)", type(error).__name__)
                    if not (attempt_idx == 0 and had_prefetched):
                        break
                except Exception as error:  # noqa: BLE001 - retry with fresh resolution, never retain signed errors
                    log.warning("Playback preparation failed (%s)", type(error).__name__)
            if entry.fallback is not None:
                if self._telemetry is not None:
                    self._telemetry.incr("playback", "fallback_used")
                    self._telemetry.record_event("playback", "fallback_used", outcome="warning", detail=entry.primary.kind.value)
                try:
                    if not self._owned() or not self._voice_client.is_connected():
                        return None
                    return await self._create(self._fallback_entry(entry), reuse_prefetch=False)
                except Exception as error:  # noqa: BLE001
                    log.warning("Playback preparation failed (%s)", type(error).__name__)
            return None

    def _after_callback(
        self, generation: int, completion: asyncio.Future[bool]
    ) -> Callable[[Exception | None], None]:
        loop = completion.get_loop()

        def complete(failed: bool) -> None:
            if generation == self._generation and not completion.done():
                completion.set_result(failed)

        def after(error: Exception | None) -> None:
            try:
                loop.call_soon_threadsafe(complete, error is not None)
            except RuntimeError:
                pass  # The event loop has already closed; no coroutine was created.

        return after

    async def _run(self, previous: PlaybackEntry | None = None) -> None:
        while True:
            async with self._lock:
                if self._closed or not self._running:
                    return
                generation = self._generation
                if not self._queue and self._next_entry is None:
                    self._running = False
                    self._current = None
                    # Nothing is left to honor a pause recorded for a source
                    # that is gone; a stale intent must not pause a fresh
                    # queue a listener starts later.
                    self._pause_on_start = False
                    self._paused = False
                    self._paused_at = None
                    ended = previous
                    entry = None
                else:
                    ended = None
                    if self._next_entry is not None:
                        entry = self._next_entry
                    else:
                        entry = self._queue.popleft()
                        self._queue_cache = None
                    self._next_entry = None
                    self._current = entry
                    self._generation += 1
                    generation = self._generation
            if entry is None:
                if ended is not None:
                    await self._notify("ended", ended, generation)
                if self._generation != generation:
                    return
                previous = None
                continue
            audio: _OwnedAudio | None = None
            failed = False
            try:
                prepared = await self._prepare(entry)
                if prepared is None:
                    failed = True
                else:
                    entry, audio = prepared
                    completion: asyncio.Future[bool] = (
                        asyncio.get_running_loop().create_future()
                    )

                    async with self._lock:
                        if self._generation != generation or self._closed:
                            return
                        # Fallback changes the primary reference. Transfer its
                        # lease before either playing or taking the lost-voice
                        # failure path, so both paths release the effective one.
                        if self._current is not None and self._current.primary != entry.primary:
                            if self._source_leases is not None:
                                self._source_leases.retain(entry.primary)
                            self._release_entry(self._current)
                        self._current = entry
                        if not self._owned() or not self._voice_client.is_connected():
                            failed = True
                        else:
                            self._source = audio
                            self._voice_client.play(
                                audio,
                                after=self._after_callback(generation, completion),
                            )
                            self._started_at = time.monotonic()
                            if self._pause_on_start:
                                try:
                                    self._voice_client.pause()
                                except Exception:
                                    try:
                                        self._voice_client.stop()
                                    except Exception:
                                        pass
                                    self._source = None
                                    raise
                                self._paused = True
                                self._paused_at = self._started_at
                            self._pause_on_start = False
                    if not failed:
                        if self._telemetry is not None:
                            self._telemetry.incr("playback", "started")
                            self._telemetry.record_event("playback", "track_started", detail=entry.primary.kind.value)
                        await self._notify("started", entry, generation)
                        async with self._lock:
                            if self._generation != generation or self._closed:
                                return
                            self._sync_prefetch_locked()
                        failed = await completion
                        if self._source is audio:
                            self._source = None
            except Exception as error:  # noqa: BLE001 - sync voice errors follow the normal failure path
                log.warning("Playback failed (%s)", type(error).__name__)
                failed = True
            finally:
                if audio is not None:
                    try:
                        if not audio.is_cleaned:
                            cleanup = asyncio.create_task(asyncio.to_thread(audio.cleanup))
                            await shield_and_retain(self._retained_tasks, cleanup)
                    finally:
                        if self._source is audio:
                            self._source = None
            async with self._lock:
                if generation != self._generation or self._closed:
                    return
                self._current = None
                self._paused = False
                # A failed paused seek/rebuffer must not transfer its pause
                # intent to an unrelated waiting song.
                self._pause_on_start = False
                self._started_at = self._paused_at = None
                self._failures = self._failures + 1 if failed else 0
                if failed or self._repeat == "off":
                    self._release_entry(entry)
                if self._failures >= 3:
                    self._running = False
                elif not failed and self._repeat != "off":
                    repeated = replace(entry, entry_id=secrets.token_hex(12), start_time=0, replaces_entry_id=None)
                    if self._repeat == "track":
                        self._next_entry = repeated
                    else:
                        # Transfer the next waiting track into the active slot
                        # before recycling this one; total ownership stays at
                        # capacity + one and no repeat item is silently lost.
                        if len(self._queue) >= self._capacity:
                            self._next_entry = self._queue.popleft()
                            self._queue_cache = None
                        self._queue.append(repeated)
                        self._queue_cache = None
            if failed:
                if self._telemetry is not None:
                    self._telemetry.incr("playback", "failed")
                    self._telemetry.record_event("playback", "track_failed", outcome="error", detail=entry.primary.kind.value)
                await self._notify("failed", entry, generation)
                previous = None
            else:
                if self._telemetry is not None:
                    self._telemetry.incr("playback", "finished_clean")
                previous = entry
            if self._generation != generation:
                return


__all__ = ("NativePlaybackSession", "SessionVoiceClient")
