"""Shared bounded sliding-window resolution and progress reporting for imports."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

import discord

from .interfaces import PlaybackSession
from .models import PlaybackEntry

T = TypeVar("T")
R = TypeVar("R")


@dataclass(frozen=True, slots=True)
class ImportSpec:
    """Display and cancellation metadata shared by collection importers."""

    guild_id: int
    stop_generation: int
    cancel: asyncio.Event
    message: discord.Message
    title: str
    color: Any
    total: int
    batch_size: int = 8


async def bounded_map(
    items: Sequence[T],
    worker: Callable[[T], Awaitable[R]],
    *,
    concurrency: int,
    should_stop: Callable[[], bool] | None = None,
) -> AsyncIterator[R | BaseException]:
    """Run ``worker`` over ``items`` with a bounded ordered sliding window.

    Peeks before popping so external cancellation during ``await task`` still
    cancels and reaps the active task in ``finally``. Captures ``Exception``
    per item so callers can skip individual failures without aborting the batch.
    """
    total = len(items)
    if total == 0 or concurrency <= 0:
        return
    in_flight: deque[asyncio.Task[R]] = deque()
    next_idx = 0
    try:
        while next_idx < min(concurrency, total):
            if should_stop is not None and should_stop():
                return
            in_flight.append(asyncio.create_task(worker(items[next_idx])))
            next_idx += 1
        while in_flight:
            task = in_flight[0]
            try:
                result: R | BaseException = await task
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - caller decides per-item failure policy
                result = error
            in_flight.popleft()
            yield result
            if next_idx < total and (should_stop is None or not should_stop()):
                in_flight.append(asyncio.create_task(worker(items[next_idx])))
                next_idx += 1
    finally:
        if in_flight:
            for task in in_flight:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*in_flight, return_exceptions=True)


class CollectionImporter:
    """Owns progress edit rate limiting, status embeds, and collection admission."""

    __slots__ = ("last_progress_edit", "_ratelimit_provider")

    def __init__(self, ratelimit_provider: Callable[[], float]) -> None:
        self.last_progress_edit: dict[int, float] = {}
        self._ratelimit_provider = ratelimit_provider

    def clear(self) -> None:
        """Forget all progress edit timestamps on cog unload."""
        self.last_progress_edit.clear()

    @staticmethod
    def import_status(
        interrupted: bool, cancel: asyncio.Event, *, capacity: bool = False,
    ) -> str:
        """One status rule for every collection import."""
        if capacity:
            return "Stopped"
        return "Cancelled" if interrupted or cancel.is_set() else "Finished"

    @staticmethod
    async def edit_import_status(
        message: discord.Message | None,
        label: str,
        status: str,
        *,
        queued: int,
        total: int,
        skipped: int,
        color: Any,
        pending: int = 0,
        capacity: bool = False,
        partial: bool = False,
    ) -> None:
        """Best-effort final edit of a collection-import progress message."""
        if message is None:
            return
        title = f"Import failed: {label}" if status == "Failed" else f"{status} importing {label}"
        description = f"Queued {queued}/{total}. Skipped {skipped}."
        if pending:
            description = f"{description} {pending} not attempted."
        if capacity:
            description = f"{description} The queue was full; clear it and retry."
        if partial and status == "Finished":
            description = f"{description} The playlist listing was partial; later tracks may be missing."
        embed = discord.Embed(title=title, description=description, color=color)
        try:
            await message.edit(embed=embed)
        except Exception:  # noqa: BLE001 - best-effort status update
            return

    def prune_progress_edits(self, now: float) -> None:
        """Forget edit timestamps whose rate-limit window has already passed."""
        window = self._ratelimit_provider()
        stale = [
            message_id
            for message_id, edited_at in self.last_progress_edit.items()
            if now - edited_at >= window
        ]
        for message_id in stale:
            self.last_progress_edit.pop(message_id, None)

    async def edit_progress_message(self, msg: discord.Message, embed: discord.Embed) -> None:
        """Rate-limit progress edits per message so concurrent imports never collide."""
        now = asyncio.get_running_loop().time()
        last_edit = self.last_progress_edit.get(msg.id)
        if last_edit is not None and now - last_edit < self._ratelimit_provider():
            return
        try:
            await msg.edit(embed=embed)
        except Exception:  # noqa: BLE001 - best-effort progress edit
            return
        self.prune_progress_edits(now)
        self.last_progress_edit[msg.id] = now

    async def admit_entries(
        self,
        ctx: Any,
        session: PlaybackSession,
        entries: AsyncIterable[PlaybackEntry | BaseException],
        spec: ImportSpec,
        *,
        admit_entry: Callable[..., Awaitable[str]],
        is_current: Callable[[], Awaitable[bool]],
    ) -> tuple[int, int, bool, bool]:
        """Admit a collection import stream, reporting rate-limited progress as it goes."""
        queued = skipped = processed = 0
        capacity_hit = False
        interrupted = False
        async for item in entries:
            if not await is_current():
                interrupted = True
                break
            if isinstance(item, BaseException):
                if not isinstance(item, Exception):
                    raise item
                skipped += 1
                processed += 1
            else:
                outcome = await admit_entry(
                    ctx, session, item, show_embed=False, stop_generation=spec.stop_generation,
                )
                processed += 1
                if outcome != "queued":
                    capacity_hit = outcome == "capacity"
                    if capacity_hit:
                        skipped += 1
                    interrupted = True
                    break
                queued += 1
            if processed % spec.batch_size == 0:
                await self.edit_progress_message(spec.message, discord.Embed(
                    title=spec.title,
                    description=f"Queued {queued}/{spec.total}. Skipped {skipped}.",
                    color=spec.color,
                ))
        return queued, skipped, capacity_hit, interrupted
