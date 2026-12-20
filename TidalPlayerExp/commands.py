"""Shared prefix/slash playback controls; sessions own all queue mutations."""
from __future__ import annotations

import asyncio
from typing import Literal

import discord
from redbot.core import app_commands, commands

from .domain.normalization import format_duration
from .playback.errors import PlaybackUnavailable
from .playback.interfaces import PlaybackSession
from .playback.requests import current_request, playback_request
from .providers.urls import parse_provider_url
from .ui.display import escape_display
from .ui.notice import NoticeView, skip_notice, stop_notice

# A cancelled import that is stuck in a provider call must not keep the guild's
# batch claim until unload; stop releases it after this bounded grace.
BATCH_RELEASE_GRACE = 5.0


def parse_position(value: str) -> int | None:
    """Parse a bounded absolute timestamp without accepting signs or fractions."""
    if len(value) > 12:
        return None
    parts = value.strip().split(":")
    if not 1 <= len(parts) <= 3 or any(not item.isascii() or not item.isdecimal() for item in parts):
        return None
    values = [int(item) for item in parts]
    if any(item >= 60 for item in values[1:]):
        return None
    total = 0
    for item in values:
        total = total * 60 + item
    return total


def _cooldown_query(ctx: commands.Context) -> str:
    """Read the requested query, whichever way the command was invoked.

    Cooldowns are prepared before the arguments are parsed, so the parsed
    query is not always available. A slash invocation carries its options
    and a prefix invocation carries the message text.
    """
    kwargs = getattr(ctx, "kwargs", None) or {}
    if kwargs.get("query"):
        return str(kwargs["query"]).lower()
    interaction = getattr(ctx, "interaction", None)
    data = getattr(interaction, "data", None) if interaction is not None else None
    if data:
        def _find_query(options: list[object]) -> str | None:
            for option in options:
                if not isinstance(option, dict):
                    continue
                nested = option.get("options")
                if isinstance(nested, list):
                    found = _find_query(nested)
                    if found is not None:
                        return found
                if str(option.get("name", "")).lower() == "query":
                    return str(option.get("value", "")).lower()
            return None

        options = data.get("options") or []
        query_val = _find_query(options)
        if query_val is not None:
            return query_val
        return " ".join(str(option.get("value", "")) for option in options if isinstance(option, dict)).lower()
    message = getattr(ctx, "message", None)
    content = str(getattr(message, "content", "") or "")
    prefix = str(getattr(ctx, "prefix", "") or "")
    if prefix and content.startswith(prefix):
        content = content[len(prefix):].lstrip()
    command = getattr(ctx, "command", None)
    name = str(getattr(command, "qualified_name", "") or "")
    if name and content.lower().startswith(name.lower()):
        content = content[len(name):].lstrip()
    if name.lower() == "playfrom":
        parts = content.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in {"tidal", "youtube", "soundcloud"}:
            content = parts[1]
    return content.lower()


_IMPORT_COOLDOWN = 10.0
_IMPORT_CONTENT_TYPES = frozenset({"album", "playlist", "mix"})


def _is_import_query(query: str) -> bool:
    """Recognise a collection URL without misreading words like 'remix'."""
    try:
        parsed = parse_provider_url(query)
    except ValueError:
        return False
    return parsed is not None and parsed.content_type in _IMPORT_CONTENT_TYPES


def playback_cooldown(ctx: commands.Context) -> commands.Cooldown:
    """Per-user cooldown: 3.5s for searches/tracks, 10s for playlist/album imports."""
    if _is_import_query(_cooldown_query(ctx)):
        return commands.Cooldown(1, _IMPORT_COOLDOWN)
    return commands.Cooldown(1, 3.5)


class PlaybackCommands:
    """Command mixin using the cog's native backend and existing controller lifecycle."""

    async def _defer(self, ctx: commands.Context) -> None:
        """Defer only interactions so prefix commands don't trigger unnecessary typing."""
        if getattr(ctx, "interaction", None) is not None:
            response = getattr(ctx.interaction, "response", None)
            if response is not None and response.is_done():
                return
            try:
                if hasattr(ctx, "defer") and callable(ctx.defer):
                    await ctx.defer()
                else:
                    interaction = ctx.interaction
                    response = getattr(interaction, "response", None)
                    if response is not None and not response.is_done():
                        await interaction.response.defer()
            except discord.NotFound:
                # 10062: the interaction token is gone (the handler started too
                # late, or the click predates a restart). Nothing can be
                # answered, so abort the invocation instead of leaving an
                # unhandled task exception in the command tree.
                raise asyncio.CancelledError from None
            except (discord.InteractionResponded, discord.HTTPException) as error:
                if isinstance(error, discord.InteractionResponded) or getattr(error, "code", None) == 40060:
                    return
                raise

    async def cog_before_invoke(self, ctx: commands.Context) -> None:
        if getattr(ctx, "interaction", None) is not None:
            await self._defer(ctx)

    async def _reply(self, ctx: commands.Context, text: str) -> None:
        await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())

    async def _reply_notice(self, ctx: commands.Context, view: NoticeView) -> None:
        """Send a Components V2 confirmation that can never ping."""
        try:
            await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        except BaseException:
            view.stop()
            raise

    async def _control_session(self, ctx: commands.Context) -> PlaybackSession | None:
        await self._defer(ctx)
        if ctx.guild is None or self._closing:
            await self._reply(ctx, "Playback is unavailable here.")
            return None
        session = await self.backend.get(ctx.guild.id)
        channel = getattr(getattr(ctx.author, "voice", None), "channel", None)
        if session is None:
            await self._reply(ctx, "There is no active player.")
            return None
        if channel is None or session.snapshot().channel_id != channel.id:
            await self._reply(ctx, "Join the bot's voice channel to control playback.")
            return None
        return session

    def _cancel_imports(self, guild_id: int) -> None:
        self._stop_generations[guild_id] += 1
        self._guild_generations[guild_id] += 1
        event = self._cancel_events.get(guild_id)
        if event is None or event.is_set():
            return
        event.set()
        # The owner task releases the claim when it reaches its finally block;
        # if it is wedged in a provider call, force the release after a grace
        # so a later request is not rejected as "batch in progress" forever.
        task = asyncio.create_task(self._release_batch_after_grace(guild_id, event))
        self._tasks.add(task)

        def _done(finished: asyncio.Task[None]) -> None:
            self._tasks.discard(finished)
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(_done)

    async def _release_batch_after_grace(self, guild_id: int, event: asyncio.Event) -> None:
        """Release a cancelled batch claim once its wind-down grace expires."""
        await asyncio.sleep(BATCH_RELEASE_GRACE)
        self._release_batch(guild_id, event)

    async def _stop_playback(self, guild_id: int) -> None:
        """One Stop implementation for command, slash command, and player button."""
        admission_gen = self._admission_generations.get(guild_id, 0)
        self._cancel_imports(guild_id)
        self._cancel_guild_background_tasks(guild_id)
        session = await self.backend.get(guild_id)
        if session is not None:
            # The session releases each entry's source lease (and with it any
            # attachment registration) while clearing; discarding here would
            # either duplicate that or target entries it no longer owns.
            await session.stop(clear_queue=True)
        # If another user admitted/started a fresh track while stop() was
        # awaiting cleanup, keep that new track's panel and metadata intact.
        if self._admission_generations.get(guild_id, 0) != admission_gen:
            return
        if session is not None and session.snapshot().current is not None:
            return
        self._current_entries.pop(guild_id, None)
        self._current_meta.pop(guild_id, None)
        self._controller_meta.pop(guild_id, None)
        message = self._controller_messages.pop(guild_id, None)
        self._stop_controller_view(guild_id)
        if message is not None:
            try:
                await message.delete()
            except discord.HTTPException:
                pass

    def _can_cancel_request(self, ctx: commands.Context, session: PlaybackSession | None) -> bool:
        """Check voice authority even while Discord's handshake is unpublished."""
        if ctx.guild is None or self._closing:
            return False
        channel = getattr(getattr(ctx.author, "voice", None), "channel", None)
        if channel is None:
            return False
        connecting = getattr(getattr(ctx.guild, "voice_client", None), "channel", None)
        connecting_id = getattr(connecting, "id", None)
        if session is not None:
            target_id = session.snapshot().channel_id or connecting_id
            return target_id is not None and target_id == channel.id
        return connecting_id is None or connecting_id == channel.id

    @commands.hybrid_command(name="stop")
    @commands.guild_only()
    async def stop_command(self, ctx: commands.Context) -> None:
        """Stop playback, clear waiting songs, and cancel pending imports/lookups."""
        await self._defer(ctx)
        if ctx.guild is None:
            await self._reply(ctx, "Playback is unavailable here.")
            return
        session = await self.backend.get(ctx.guild.id)
        if not self._can_cancel_request(ctx, session):
            await self._reply(ctx, "Join the bot's voice channel to stop playback.")
            return
        who = getattr(ctx.author, "mention", None) or "Someone"
        await self._stop_playback(ctx.guild.id)
        await self._reply_notice(ctx, stop_notice(who, "Queue has been cleared and imports cancelled."))

    @commands.hybrid_group(name="remove", fallback="track", invoke_without_command=True)
    @commands.guild_only()
    @app_commands.describe(index="Queue position to remove (1 is the next waiting song)")
    async def remove_command(self, ctx: commands.Context, index: commands.Range[int, 1]) -> None:
        """Remove a waiting track by position. 1 is the next song, not the current one."""
        session = await self._control_session(ctx)
        if session is None:
            return
        removed = await session.remove(index)
        if removed is None:
            await self._reply(ctx, "Invalid queue position. Use queue; 1 is the next song.")
            return
        # `session.remove` already released the entry's lease and attachment.
        await self._reply(ctx, f"Removed #{index}: {escape_display(removed.meta.get('title') or 'Unknown track')}.")
        if index == 1:
            await self._refresh_controller(ctx.guild.id, force=True)

    @remove_command.command(name="all")
    async def remove_all(self, ctx: commands.Context) -> None:
        """Clear waiting tracks and imports without stopping the current song."""
        await self._clear_waiting(ctx)

    async def _clear_waiting(self, ctx: commands.Context) -> None:
        """Shared validated implementation; never invoke another command callback."""
        await self._defer(ctx)
        if ctx.guild is None:
            await self._reply(ctx, "Playback is unavailable here.")
            return
        session = await self.backend.get(ctx.guild.id)
        if not self._can_cancel_request(ctx, session):
            await self._reply(ctx, "Join the bot's voice channel to clear the queue.")
            return
        self._cancel_imports(ctx.guild.id)
        # `clear_queue` releases each removed entry's lease; no extra discard.
        count = await session.clear_queue() if session is not None else 0
        await self._reply(ctx, f"Cleared {count} waiting track(s). Current playback continues.")
        if count > 0:
            await self._refresh_controller(ctx.guild.id, force=True)

    @commands.hybrid_command(name="clear")
    @commands.guild_only()
    async def clear_command(self, ctx: commands.Context) -> None:
        """Clear waiting tracks and imports without stopping the current song."""
        await self._clear_waiting(ctx)

    @commands.hybrid_command(name="volume")
    @commands.guild_only()
    @app_commands.describe(percent="Volume percentage from 0 (muted) to 150")
    async def volume_command(self, ctx: commands.Context, percent: commands.Range[int, 0, 150] | None = None) -> None:
        """Show or set server volume, from 0 (muted) to 150 percent."""
        if percent is None:
            await self._defer(ctx)
            if ctx.guild is None or self._closing:
                await self._reply(ctx, "Playback is unavailable here.")
                return
            session = await self.backend.get(ctx.guild.id)
            current_vol = session.snapshot().volume if session is not None else await self.config.guild(ctx.guild).volume()
            await self._reply(ctx, f"Volume: {current_vol}%.")
            return
        session = await self._control_session(ctx)
        if session is None:
            return
        if not 0 <= percent <= 150:
            await self._reply(ctx, "Volume must be between 0 and 150.")
            return
        if self._closing or await self.backend.get(ctx.guild.id) is not session:
            await self._reply(ctx, "The voice session changed. Try volume again.")
            return
        try:
            await session.set_volume(percent)
        except PlaybackUnavailable:
            await self._reply(ctx, "The voice session changed. Try volume again.")
            return
        async with self._guild_lock(ctx.guild.id):
            if not self._closing and await self.backend.get(ctx.guild.id) is session:
                await self.config.guild(ctx.guild).volume.set(percent)
                cache = getattr(self, "_guild_settings_cache", None)
                if cache is not None and ctx.guild.id in cache:
                    cache[ctx.guild.id]["volume"] = percent
        await self._reply(ctx, f"Volume: {percent}%." + (" Amplification is peak-limited." if percent > 100 else ""))

    @commands.hybrid_command(name="pause")
    @commands.guild_only()
    async def pause_command(self, ctx: commands.Context) -> None:
        """Pause current audio."""
        await self._pause_command(ctx, True)

    @commands.hybrid_command(name="resume")
    @commands.guild_only()
    async def resume_command(self, ctx: commands.Context) -> None:
        """Resume paused audio."""
        await self._pause_command(ctx, False)

    async def _pause_command(self, ctx: commands.Context, paused: bool) -> None:
        session = await self._control_session(ctx)
        if session is not None:
            changed = await session.set_paused(paused)
            await self._reply(ctx, ("Paused." if paused else "Resumed.") if changed else "Nothing is playing.")
            if changed:
                await self._refresh_controller(ctx.guild.id, force=True)
                await self._sync_controller_progress(ctx.guild.id)

    @commands.hybrid_command(name="skip")
    @commands.guild_only()
    async def skip_command(self, ctx: commands.Context) -> None:
        """Skip the current song and continue with the next waiting track."""
        session = await self._control_session(ctx)
        if session is None:
            return
        current = session.snapshot().current
        meta = current.meta if current is not None else None
        who = getattr(ctx.author, "mention", None) or "Someone"
        # The entry identity is verified under the session lock, so the card
        # always names the track the skip actually stopped.
        entry_id = current.entry_id if current is not None else None
        if not await session.skip(entry_id=entry_id):
            await self._reply(ctx, "Nothing is playing.")
            return
        await self._reply_notice(ctx, skip_notice(who, meta))

    @commands.hybrid_command(name="move")
    @commands.guild_only()
    @app_commands.describe(index="Current queue position (1 is next)", destination="New queue position (1 is next)")
    async def move_command(self, ctx: commands.Context, index: commands.Range[int, 1], destination: commands.Range[int, 1]) -> None:
        """Move a queued song between one-based positions; e.g. move 5 1."""
        session = await self._control_session(ctx)
        if session is not None:
            moved = await session.move(index, destination)
            await self._reply(ctx, f"Moved #{index} to #{destination}." if moved else "Invalid queue positions. Use queue to see current numbers.")
            if moved and index != destination and 1 in (index, destination):
                await self._refresh_controller(ctx.guild.id, force=True)

    @commands.hybrid_command(name="shuffle")
    @commands.guild_only()
    async def shuffle_command(self, ctx: commands.Context) -> None:
        """Shuffle waiting tracks without interrupting the current song."""
        session = await self._control_session(ctx)
        if session is not None:
            before_queued = session.snapshot().queued
            before_next = before_queued[0].entry_id if before_queued else None
            shuffled = await session.shuffle_queue()
            await self._reply(ctx, "Waiting tracks shuffled." if shuffled else "Queue at least two waiting tracks first.")
            if shuffled:
                after_queued = session.snapshot().queued
                after_next = after_queued[0].entry_id if after_queued else None
                if before_next != after_next:
                    await self._refresh_controller(ctx.guild.id, force=True)

    @commands.hybrid_command(name="repeat")
    @commands.guild_only()
    @app_commands.describe(mode="Repeat mode: off, track, or queue")
    async def repeat_command(self, ctx: commands.Context, mode: Literal["off", "track", "queue"]) -> None:
        """Repeat the current track, the queue, or turn repeat off."""
        session = await self._control_session(ctx)
        if session is not None:
            await session.set_repeat(mode)
            await self._reply(ctx, f"Repeat: {mode}. Skipped and failed tracks do not repeat.")

    @commands.hybrid_command(name="seek")
    @commands.guild_only()
    @app_commands.describe(position="Target time in seconds, MM:SS, or HH:MM:SS")
    async def seek_command(self, ctx: commands.Context, position: str) -> None:
        """Seek to seconds, MM:SS, or HH:MM:SS in a finite track."""
        session = await self._control_session(ctx)
        if session is None:
            return
        seconds = parse_position(position)
        if seconds is None or not await session.seek(seconds):
            await self._reply(ctx, "Use a position inside the current track, such as 90 or 1:30. Live/unknown-length sources cannot be sought.")
            return
        await self._reply(ctx, f"Seeking to {format_duration(seconds)}.")

    @commands.hybrid_command(name="replay")
    @commands.guild_only()
    async def replay_command(self, ctx: commands.Context) -> None:
        """Restart the current finite track from the beginning."""
        session = await self._control_session(ctx)
        if session is not None:
            restarted = await session.seek(0)
            await self._reply(ctx, "Restarting the current track." if restarted else "No seekable track is playing.")

    @commands.hybrid_command(name="retry")
    @commands.guild_only()
    async def retry_command(self, ctx: commands.Context) -> None:
        """Resume waiting tracks after repeated playback failures halted the queue."""
        session = await self._control_session(ctx)
        if session is not None:
            resumed = await session.resume_queue()
            await self._reply(ctx, "Retrying the waiting queue." if resumed else "There is no stopped queue to retry.")

    @commands.hybrid_command(name="autoplay")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(mode="Turn automatic TIDAL recommendations on or off")
    async def autoplay_command(self, ctx: commands.Context, mode: Literal["on", "off"] | None = None) -> None:
        """Show or set automatic recommendations (Manage Server permission required)."""
        # Toggling autoplay is a server setting, not a transport control: it must
        # not require the caller to be listening in the bot's voice channel.
        await self._defer(ctx)
        if ctx.guild is None or self._closing:
            await self._reply(ctx, "Playback is unavailable here.")
            return
        enabled = await self._set_autoplay(ctx.guild, mode == "on" if mode is not None else None)
        await self._reply(ctx, f"Autoplay: {'on' if enabled else 'off'}.")
        if mode is not None and ctx.guild.id in self._controller_messages:
            await self._refresh_controller(ctx.guild.id, force=True)

    @commands.hybrid_command(name="playnext")
    @commands.guild_only()
    @playback_request()
    @commands.dynamic_cooldown(playback_cooldown, commands.BucketType.user)
    @app_commands.describe(query="Song link or search query to queue next")
    async def playnext_command(self, ctx: commands.Context, *, query: str) -> None:
        """Queue one song/search result next without interrupting playback."""
        request = current_request(self, ctx)
        if request is not None:
            request.next_up = True
        await self._play_request(ctx, query=query)

    @commands.hybrid_command(name="musichelp")
    async def musichelp_command(self, ctx: commands.Context) -> None:
        """Explain native music commands, queue positions, and file playback."""
        await self._defer(ctx)
        await self._reply(ctx,
            "**Native music commands**\n"
            "`play <link/search>` — TIDAL, YouTube, SoundCloud, Bandcamp, or Spotify imports.\n"
            "`playfrom <platform> <search>` — choose tidal, youtube, or soundcloud; `/play` stays query-only.\n"
            "`yplay <search/link>` — force YouTube search or one YouTube video, never a TIDAL match.\n"
            "`playfile` or `/playfile file:<upload>` — Play audio/video uploads (including MP4), up to 50 MiB.\n"
            "`queue` · `now` · `tidalsearch <query>`\n"
            "`pause` · `resume` · `skip` · `stop` (stops audio, clears queue, cancels imports)\n"
            "`remove 1` removes the next waiting song; any valid queue number works. "
            "`remove all` or `clear` clears waiting songs/imports but keeps current audio. Slash: `/remove track index:1`, `/remove all`, or `/clear`.\n"
            "`playnext <link/search>` · `move 5 1` · `shuffle` · `repeat off/track/queue`\n"
            "`volume 0–150` · `seek 1:30` · `replay` · `retry` · `autoplay on/off`\n"
            "`tplaylist` manages TIDAL playlists; `setup` handles provider logins and diagnostics (bot owner). "
            "`autoplay`, `tfilter`, and `tinteractive` require Manage Server.\n"
            "Playback controls require the bot's voice channel. Voice disconnects automatically after two idle minutes. "
            "Volume changes may briefly rebuffer. Files are streamed, not permanently downloaded; expired uploads need re-uploading.")
