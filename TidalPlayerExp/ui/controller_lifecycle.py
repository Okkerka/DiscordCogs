"""Controller panel lifecycle, progress bar loop, and button handlers mixin."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable
from typing import Any, Callable

import discord

from ..playback._tasks import retain_task
from ..playback.errors import PlaybackUnavailable
from ..playback.models import PlaybackSnapshot
from ..playback.telemetry import track_optional
from ..providers.tidal_handler import (
    log_provider_failure as _log_provider_failure,
)
from .controller import PlayerControllerView
from .embeds import make_queue_embed
from .interactions import safe_defer, safe_followup, safe_send_response
from .notice import skip_notice, stop_notice

log = logging.getLogger("red.tidalplayerexp")

CONTROLLER_REFRESH_COOLDOWN = 3.0
CONTROLLER_PROGRESS_INTERVAL = 10.0
QUEUED_EMBED_DELETE_DELAY = 60.0


def _tp_attr(name: str, default: Any) -> Any:
    """Resolve module-level settings dynamically so monkeypatches on tidalplayer apply."""
    mod = sys.modules.get("TidalPlayerExp.tidalplayer")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


async def _delete_message_safe(message: discord.Message) -> None:
    """Delete a Discord message, silently ignoring all expected errors."""
    try:
        await message.delete()
    except (discord.HTTPException, discord.Forbidden, discord.NotFound):
        pass


class ControllerLifecycleMixin:
    """Owns controller message/view locks, adaptive progress ticks, and UI callbacks."""

    def _stop_controller_view(self, guild_id: int) -> None:
        view = self._controller_views.pop(guild_id, None)
        if view is not None:
            view.stop()

    def _controller_lock(self, guild_id: int) -> asyncio.Lock:
        """Share a lock while updates own or await it; release idle guild keys."""
        lock = self._controller_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._controller_locks[guild_id] = lock
        return lock

    async def _activate_controller_view(
        self,
        guild_id: int,
        view: PlayerControllerView,
        operation: Callable[[PlayerControllerView], Awaitable[Any]],
        *,
        still_current: Callable[[], Awaitable[bool]] | None = None,
    ) -> Any:
        acquired = False
        try:
            async with self._controller_lock(guild_id):
                acquired = True
                return await self._activate_controller_view_locked(
                    guild_id, view, operation, still_current=still_current,
                )
        finally:
            if not acquired:
                view.stop()

    async def _activate_controller_view_locked(
        self,
        guild_id: int,
        view: PlayerControllerView,
        operation: Callable[[PlayerControllerView], Awaitable[Any]],
        *,
        still_current: Callable[[], Awaitable[bool]] | None = None,
    ) -> Any:
        """Publish under the guild controller lock and own every rejection path."""
        published = False
        try:
            if self._closing or (still_current is not None and not await still_current()):
                return None
            result = await operation(view)
            if self._closing or (still_current is not None and not await still_current()):
                return None
            previous = self._controller_views.pop(guild_id, None)
            self._controller_views[guild_id] = view
            published = True
            prev_key = getattr(previous, "_cache_key", None) if previous is not None else None
            new_key = getattr(view, "_cache_key", None)
            if previous is not None and (
                (prev_key is not None or new_key is not None) and prev_key != new_key
            ):
                previous.stop()
            return result
        finally:
            if not published:
                view.stop()

    def _cancel_controller_progress(self, guild_id: int) -> None:
        """Cancel any periodic progress bar updater for *guild_id*."""
        task = self._progress_tasks.pop(guild_id, None)
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _schedule_controller_progress(self, guild_id: int) -> None:
        """Start or keep one periodic progress bar updater for the active track."""
        if self._closing or guild_id not in self._controller_messages:
            return
        entry = self._current_entries.get(guild_id)
        if entry is None:
            return
        expected_name = f"tidalplayer-controller-progress-{guild_id}-{entry.entry_id}"
        existing = self._progress_tasks.get(guild_id)
        if existing is not None and not existing.done():
            if existing.get_name() == expected_name:
                return
            existing.cancel()
        task = asyncio.create_task(
            self._controller_progress_loop(guild_id, entry.entry_id),
            name=expected_name,
        )
        self._progress_tasks[guild_id] = task

    async def _sync_controller_progress(self, guild_id: int) -> None:
        """Align the periodic progress task with the session's live play/pause state."""
        if self._closing or guild_id not in self._controller_messages:
            self._cancel_controller_progress(guild_id)
            return
        session = await self.backend.get(guild_id)
        if session is None:
            self._cancel_controller_progress(guild_id)
            return
        snapshot = session.snapshot()
        if snapshot.current is None or snapshot.paused:
            self._cancel_controller_progress(guild_id)
        else:
            self._schedule_controller_progress(guild_id)

    @staticmethod
    def _effective_progress_interval(base_interval: float, duration: Any) -> float:
        if (
            base_interval >= 1.0
            and isinstance(duration, int)
            and not isinstance(duration, bool)
            and duration > 0
        ):
            return max(base_interval, min(30.0, duration / 16.0))
        return base_interval

    async def _controller_progress_loop(self, guild_id: int, entry_id: str) -> None:
        """Refresh the live controller panel periodically while a track plays."""
        consecutive_failures = 0
        duration: Any = None
        try:
            while not self._closing:
                base_interval = float(_tp_attr("CONTROLLER_PROGRESS_INTERVAL", CONTROLLER_PROGRESS_INTERVAL))
                if base_interval <= 0:
                    break
                if duration is None:
                    entry = self._current_entries.get(guild_id)
                    if entry is not None and entry.entry_id == entry_id:
                        duration = entry.meta.get("duration")
                interval = self._effective_progress_interval(base_interval, duration)
                delay = (
                    interval
                    if consecutive_failures == 0
                    else min(60.0, interval * (2 ** consecutive_failures))
                )
                await asyncio.sleep(delay)
                if self._closing or guild_id not in self._controller_messages:
                    break
                current_entry = self._current_entries.get(guild_id)
                if current_entry is None or current_entry.entry_id != entry_id:
                    break
                session = await self.backend.get(guild_id)
                if session is None:
                    break
                snapshot = session.snapshot()
                if (
                    snapshot.current is None
                    or snapshot.current.entry_id != entry_id
                    or snapshot.paused
                ):
                    break
                updated = await self._refresh_controller(guild_id, force=True)
                if updated:
                    consecutive_failures = 0
                else:
                    if guild_id not in self._controller_messages:
                        break
                    consecutive_failures += 1
                    if consecutive_failures >= 3:
                        break
                duration = snapshot.current.meta.get("duration")
                if (
                    isinstance(duration, int)
                    and not isinstance(duration, bool)
                    and duration > 0
                    and snapshot.position >= duration
                ):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.debug("Controller progress loop stopped for guild %s (%s)", guild_id, type(error).__name__)
        finally:
            task = asyncio.current_task()
            if task is not None and self._progress_tasks.get(guild_id) is task:
                self._progress_tasks.pop(guild_id, None)

    async def _controller_view(
        self,
        guild_id: int,
        paused: bool = False,
        *,
        snapshot: PlaybackSnapshot | None = None,
    ) -> PlayerControllerView:
        meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
        recommendations = self._cached_recommendations(guild_id, meta)
        autoplay_enabled = await self._get_autoplay_enabled(guild_id)
        if snapshot is None:
            session = await self.backend.get(guild_id)
            snapshot = session.snapshot() if session is not None else None
        queued = snapshot.queued if snapshot is not None else ()
        position = snapshot.position if snapshot is not None else None
        return PlayerControllerView(
            self, meta=meta, recommendations=recommendations,
            autoplay_enabled=autoplay_enabled, paused=paused,
            next_up=queued[0].meta if queued else None,
            position=position,
        )

    def _clear_controller_state(self, guild_id: int) -> discord.Message | None:
        """Synchronously clear controller state on the event loop without waiting on REST locks."""
        self._stop_controller_view(guild_id)
        message = self._controller_messages.pop(guild_id, None)
        self._controller_meta.pop(guild_id, None)
        self._current_meta.pop(guild_id, None)
        self._controller_last_refresh.pop(guild_id, None)
        self._current_entries.pop(guild_id, None)
        return message

    def _schedule_message_delete(self, message: discord.Message) -> None:
        retain_task(self._tasks, asyncio.create_task(_delete_message_safe(message)))

    async def _resend_controller_for_track_start(
        self, *, guild_id: int, ctx: Any | None = None,
    ) -> bool:
        async with self._controller_lock(guild_id):
            return await self._resend_controller_for_track_start_locked(guild_id=guild_id, ctx=ctx)

    async def _resend_controller_for_track_start_locked(
        self, *, guild_id: int, ctx: Any | None = None,
    ) -> bool:
        entry = self._current_entries.get(guild_id)
        channel = self._playback_channels.get(guild_id)
        if entry is None or channel is None or not await self._entry_is_current(guild_id, entry.entry_id):
            return False
        previous = self._controller_messages.get(guild_id)
        session = await self.backend.get(guild_id)
        if session is None:
            return False
        snapshot = session.snapshot()
        view = await self._controller_view(guild_id, snapshot.paused, snapshot=snapshot)
        published = False
        try:
            if not await self._entry_is_current(guild_id, entry.entry_id):
                return False
            last_id = getattr(channel, "last_message_id", None)
            prev_id = getattr(previous, "id", None) if previous is not None else None
            if (
                ctx is None
                and previous is not None
                and type(last_id) is int
                and type(prev_id) is int
                and last_id == prev_id
            ):
                async def still_current() -> bool:
                    return (
                        not self._closing
                        and self._controller_messages.get(guild_id) is previous
                        and await self._entry_is_current(guild_id, entry.entry_id)
                    )

                try:
                    edited = await self._activate_controller_view_locked(
                        guild_id,
                        view,
                        lambda active_view: previous.edit(
                            view=active_view,
                            allowed_mentions=discord.AllowedMentions.none(),
                        ),
                        still_current=still_current,
                    )
                    if edited is not None:
                        published = True
                        return True
                    return False
                except discord.HTTPException:
                    # Fall through to sending a fresh panel when in-place edit fails.
                    view = await self._controller_view(guild_id, snapshot.paused, snapshot=snapshot)
                    if not await self._entry_is_current(guild_id, entry.entry_id):
                        return False
            sender = ctx if ctx is not None else channel
            message = await sender.send(view=view, allowed_mentions=discord.AllowedMentions.none())
            if not await self._entry_is_current(guild_id, entry.entry_id):
                await _delete_message_safe(message)
                return False
            self._stop_controller_view(guild_id)
            old_message = self._controller_messages.pop(guild_id, None)
            self._controller_views[guild_id] = view
            self._controller_messages[guild_id] = message
            published = True
            if old_message is not None:
                self._schedule_message_delete(old_message)
            return True
        except discord.HTTPException:
            return False
        finally:
            if not published:
                view.stop()

    async def controller_skip(self, interaction: discord.Interaction) -> None:
        """Skip the track the panel showed, never the one that replaced it."""
        if interaction.guild is None:
            return
        guild_id = interaction.guild.id
        generation = self._guild_generations.get(guild_id, 0)
        if not await safe_defer(interaction):
            return
        if self._closing or generation != self._guild_generations.get(guild_id, 0):
            return
        session = await self.backend.get(guild_id)
        if session is None:
            await safe_followup(interaction, "Nothing is playing.", ephemeral=True)
            return
        current = session.snapshot().current
        if self._closing or generation != self._guild_generations.get(guild_id, 0):
            return
        if current is None:
            await safe_followup(interaction, "Nothing is playing.", ephemeral=True)
            return
        meta = current.meta
        if not await session.skip(entry_id=current.entry_id):
            await safe_followup(interaction, "Nothing is playing.", ephemeral=True)
            return
        user = getattr(interaction, "user", None)
        who = getattr(user, "mention", None) or "Someone"
        await safe_followup(
            interaction,
            view=skip_notice(who, meta),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def is_active_controller_message(self, interaction: discord.Interaction) -> bool:
        """Reject clicks coming from stale/superseded controller messages."""
        guild = getattr(interaction, "guild", None)
        msg = getattr(interaction, "message", None)
        if guild is None or msg is None:
            return True
        active = self._controller_messages.get(guild.id)
        if active is None:
            return False
        return msg is active or getattr(msg, "id", None) == getattr(active, "id", None)

    async def can_control_player(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return False
        session = await self.backend.get(interaction.guild.id)
        user_channel = getattr(getattr(interaction.user, "voice", None), "channel", None)
        return session is not None and user_channel is not None and session.snapshot().channel_id == user_channel.id

    async def can_change_guild_settings(self, interaction: discord.Interaction) -> bool:
        """Allow bot owners, Red admins, or members with Manage Guild to change shared settings."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return False
        if await self.bot.is_owner(interaction.user):
            return True
        is_admin = getattr(self.bot, "is_admin", None)
        if callable(is_admin) and await is_admin(interaction.user):
            return True
        permissions = getattr(interaction.user, "guild_permissions", None)
        return bool(getattr(permissions, "manage_guild", False))

    async def _refresh_controller(
        self,
        guild_id: int,
        interaction: discord.Interaction | None = None,
        *,
        force: bool = False,
    ) -> bool:
        async with self._controller_lock(guild_id):
            return await self._refresh_controller_locked(guild_id, interaction, force=force)

    async def _refresh_controller_locked(
        self,
        guild_id: int,
        interaction: discord.Interaction | None = None,
        *,
        force: bool = False,
    ) -> bool:
        if self._closing:
            return False
        if interaction is None and guild_id not in self._controller_messages:
            return False
        now = asyncio.get_running_loop().time()
        cooldown = float(_tp_attr("CONTROLLER_REFRESH_COOLDOWN", CONTROLLER_REFRESH_COOLDOWN))
        if interaction is None and not force:
            last = self._controller_last_refresh.get(guild_id, 0.0)
            if now - last < cooldown:
                return False
        generation = self._stop_generations.get(guild_id, 0)
        player = await self._get_session_for_guild(guild_id)
        snapshot = player.snapshot() if player else None
        entry = snapshot.current if snapshot else None
        entry_id = entry.entry_id if entry else None
        message = self._controller_messages.get(guild_id)
        if (
            interaction is not None
            and interaction.message is not None
            and message is not None
            and interaction.message is not message
            and getattr(interaction.message, "id", None) != getattr(message, "id", None)
        ):
            return False

        async def still_current() -> bool:
            if (
                self._closing
                or generation != self._stop_generations.get(guild_id, 0)
                or self._controller_messages.get(guild_id) is not message
            ):
                return False
            current_player = await self._get_session_for_guild(guild_id)
            if current_player is not player:
                return False
            current = current_player.snapshot().current if current_player else None
            return (current.entry_id if current else None) == entry_id

        paused = snapshot.paused if snapshot else False
        view = await self._controller_view(guild_id, paused, snapshot=snapshot)
        if interaction is not None:
            try:
                with track_optional(getattr(self, "telemetry", None), "controller_refresh", "edit"):
                    if interaction.response.is_done():
                        await self._activate_controller_view_locked(
                            guild_id,
                            view,
                            lambda active_view: interaction.edit_original_response(
                                view=active_view, allowed_mentions=discord.AllowedMentions.none()
                            ),
                            still_current=still_current,
                        )
                    else:
                        await self._activate_controller_view_locked(
                            guild_id,
                            view,
                            lambda active_view: interaction.response.edit_message(
                                view=active_view, allowed_mentions=discord.AllowedMentions.none()
                            ),
                            still_current=still_current,
                        )
            except discord.HTTPException:
                log.debug("Could not refresh the controller panel for guild %s", guild_id)
                return False
            if not await still_current():
                return False
            if interaction.message is not None:
                self._controller_messages[guild_id] = interaction.message
            self._controller_last_refresh[guild_id] = now
            return True
        if message is not None:
            try:
                with track_optional(getattr(self, "telemetry", None), "controller_refresh", "edit"):
                    await self._activate_controller_view_locked(
                        guild_id,
                        view,
                        lambda active_view: message.edit(view=active_view, allowed_mentions=discord.AllowedMentions.none()),
                        still_current=still_current,
                    )
            except (discord.NotFound, discord.Forbidden):
                if self._controller_messages.get(guild_id) is message:
                    self._controller_messages.pop(guild_id, None)
                    self._stop_controller_view(guild_id)
                return False
            except discord.HTTPException:
                log.debug("Could not refresh the controller message for guild %s", guild_id)
                return False
            if not await still_current():
                return False
            self._controller_last_refresh[guild_id] = now
            return True
        return False

    async def controller_toggle_autoplay(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return
        if not await self.can_change_guild_settings(interaction):
            await safe_send_response(
                interaction,
                "You need the Manage Server permission to change autoplay.",
                ephemeral=True,
            )
            return
        if not await safe_defer(interaction):
            return
        async with self._guild_lock(interaction.guild.id):
            setting = self.config.guild(interaction.guild).autoplay_enabled
            enabled = not await setting()
            await setting.set(enabled)
            if not enabled:
                task = self._autoplay_tasks.pop(interaction.guild.id, None)
                if task is not None:
                    task.cancel()
            self._autoplay_cache[interaction.guild.id] = enabled
        log.info("Autoplay %s for guild %s", "enabled" if enabled else "disabled", interaction.guild.id)
        await self._refresh_controller(interaction.guild.id, interaction)

    async def controller_toggle_pause(self, interaction: discord.Interaction) -> None:
        """Toggle the player; pause is session-wide rather than track-scoped."""
        if interaction.guild is None:
            return
        if not await safe_defer(interaction):
            return
        async with self._guild_lock(interaction.guild.id):
            session = await self.backend.get(interaction.guild.id)
            if session is None:
                await safe_followup(interaction, "No active player is available.", ephemeral=True)
                return
            new_paused = not session.snapshot().paused
            if not await session.set_paused(new_paused):
                await safe_followup(interaction, "No active player is available.", ephemeral=True)
                return
        await self._refresh_controller(interaction.guild.id, interaction)
        await self._sync_controller_progress(interaction.guild.id)

    async def controller_stop(self, interaction: discord.Interaction) -> None:
        """Stop the player and clear its queue, regardless of the current track."""
        if interaction.guild is None:
            return
        guild_id = interaction.guild.id
        if not await safe_defer(interaction):
            return
        claim = self._stop_generations.get(guild_id, 0)
        await self._stop_playback(guild_id)
        if self._stop_generations.get(guild_id, 0) != claim + 1:
            return
        user = getattr(interaction, "user", None)
        who = getattr(user, "mention", None) or "Someone"
        await safe_followup(
            interaction,
            view=stop_notice(who, "Queue has been cleared."),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def queue_recommendation(self, interaction: discord.Interaction, tidal_track: Any) -> str:
        """Queue a suggested track; returns ``queued``, ``duplicate`` or ``failed``."""
        if interaction.guild is None:
            return "failed"
        if not await safe_defer(interaction):
            return "failed"
        guild_id = interaction.guild.id
        stop_generation = self._stop_generations.get(guild_id, 0)
        generation = self._guild_generations.get(guild_id, 0)
        selected_id = str(getattr(tidal_track, "id", "") or "")
        if not selected_id:
            return "failed"
        signature = self._tidal_track_signature(tidal_track)
        try:
            if self._closing or stop_generation != self._stop_generations.get(guild_id, 0):
                return "failed"
            if generation != self._guild_generations.get(guild_id, 0):
                return "failed"
            if await self._is_current_or_queued_track(guild_id, selected_id, signature):
                return "duplicate"
            if callable(prime := getattr(self.tidal, "prime_track_cache", None)):
                prime(tidal_track)
            meta = await self._extract_meta(tidal_track)
            async with self._guild_lock(guild_id):
                if self._closing or stop_generation != self._stop_generations.get(guild_id, 0):
                    return "failed"
                if generation != self._guild_generations.get(guild_id, 0):
                    return "failed"
                session = await self.backend.get(guild_id)
                if session is None:
                    return "failed"
                if await self._is_current_or_queued_track(guild_id, selected_id, signature):
                    return "duplicate"
                entry = self._tidal_entry(tidal_track, meta, interaction.user.id)
                if not await session.enqueue(entry):
                    return "failed"
                self._admission_generations[guild_id] += 1
            await self._refresh_controller(guild_id, force=True)
            delay = float(_tp_attr("QUEUED_EMBED_DELETE_DELAY", QUEUED_EMBED_DELETE_DELAY))
            message = await safe_followup(interaction, embed=make_queue_embed(meta), wait=True)
            if message is not None and not self._closing:
                retain_task(self._tasks, asyncio.create_task(self._delete_after(message, delay)))
            return "queued"
        except asyncio.CancelledError:
            raise
        except (PlaybackUnavailable, ValueError):
            return "failed"
        except discord.HTTPException:
            return "queued"
        except Exception as error:
            _log_provider_failure("Tidal", "suggestion queue", error)
            return "failed"
