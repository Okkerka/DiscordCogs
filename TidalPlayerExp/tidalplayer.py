"""
TidalPlayerExp - experimental Tidal music integration for Red Discord Bot
Features: Hi-Res Audio, Album Art, Spotify/YT Importing, MixV2, Video URLs,
          Hybrid Slash Commands, UserPlaylist Mgmt, Rich UI
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import secrets
import unicodedata
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Mapping
from collections import OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import Any, Callable, Deque, Dict, List, Literal, Optional, Set, Tuple
from urllib.parse import parse_qs, urlsplit
from weakref import WeakSet, WeakValueDictionary

import aiohttp
import discord
from redbot.core import Config, app_commands, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.menus import SimpleMenu
from redbot.core.utils.views import SetApiView

from .config_schema import COG_IDENTIFIER, GLOBAL_DEFAULTS, GUILD_DEFAULTS, SCHEMA_VERSION
from .commands import PlaybackCommands, playback_cooldown
from .domain.models import PageResult as _PageResult
from .domain.models import TrackMeta
from .domain.candidates import NormalizedCandidate
from .domain.matching import select_best_tidal_track, select_confident_youtube_tidal_track
from .domain.identity import normalize_identity_text, recording_signature
from .domain.normalization import (
    FILTER_REGEX, ISRC_PATTERN,
    YOUTUBE_SKIP_TITLES, ensure_aware as _ensure_aware,
    format_duration, make_tidal_url, utc_now as _utc_now,
)
from .ui.embeds import (
    COLOR_BLUE, COLOR_GREEN, COLOR_PURPLE, COLOR_RED, COLOR_TEAL, Messages,
    error_embed as _error_embed, make_queue_embed, success_embed as _success_embed,
)
from .ui.controller import PlayerControllerView
from .ui.notice import skip_notice, stop_notice
from .ui.queue import QueueView
from .ui.interactions import safe_defer, safe_followup, safe_send_response
from .ui.display import clamp_text, escape_display, safe_display_url
from .ui.spotify_login import SPOTIFY_LOGIN_TTL, SpotifyCallbackModal, SpotifyLoginError, SpotifyLoginView
from .ui.track_select import TrackSelectView
from .playback.errors import PlaybackUnavailable, SourceResolutionError
from .playback.interfaces import PlaybackSession
from .playback.requests import current_request, playback_request, request_is_cancelled
from .playback.models import PlaybackEntry, PlaybackSnapshot, SourceKind, SourceReference
from .playback.ffmpeg import FFmpegSourceFactory, _default_locator as _default_ffmpeg_locator
from .playback.runtime_repair import DENO_VERSION, ManagedRuntime, RuntimeRepairError
from .playback.backend import NativePlaybackBackend
from .playback.voice_runtime import initialize_voice_runtime
from .providers.tidal_source import CompositeSourceResolver, TidalSourceResolver
from .providers.public_audio import PublicAudioResolver
from .providers.attachments import AttachmentResolver
from .providers.search import search_provider
from .providers.youtube_resolver import YouTubeResolver, YouTubeVideoMetadata, _deno_path, parse_youtube_api_duration
from .providers.tidal_handler import (
    API_SEMAPHORE_LIMIT,
    DEVICE_LOGIN_POLL_INTERVAL,
    DEVICE_LOGIN_TIMEOUT,
    FORCED_REFRESH_GRACE,
    LOGIN_CACHE_TTL,
    LOGIN_CHECK_RETRIES,
    LOGIN_CHECK_TIMEOUT,
    MAX_ITEMS,
    PAGINATION_LIMIT,
    RATELIMIT_BACKOFF_BASE,
    RATELIMIT_BACKOFF_MAX,
    RATELIMIT_MAX_RETRIES,
    TIDAL_EXECUTOR_WORKERS,
    TidalHandler,
    _CACHE_CAPS,
    await_detached as _await_detached,
    discard_task_exception as _discard_task_exception,
    is_tidal_track as _is_tidal_track,
    log_provider_failure as _log_provider_failure,
)
from .providers.tokens import TokenRepository, TokenService, TokenSnapshot
from .providers.urls import MalformedProviderURL, ProviderKind, ProviderURL, parse_provider_url

logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)

_CACHE_MISS = object()
_ACTIVE_BATCH_CANCEL: ContextVar[asyncio.Event | None] = ContextVar("active_batch_cancel", default=None)
_ORIGINAL_TIDAL_RUN_BLOCKING = TidalHandler._run_blocking



try:
    import tidalapi
    try:
        from tidalapi.media import Track as TidalTrack
        TIDAL_MODELS_AVAILABLE = True
    except ImportError:
        TidalTrack = None
        TIDAL_MODELS_AVAILABLE = False
    TIDALAPI_AVAILABLE = True
except ImportError:
    TidalTrack = None
    TIDALAPI_AVAILABLE = False
    TIDAL_MODELS_AVAILABLE = False

try:
    from googleapiclient.discovery import build
    YOUTUBE_API_AVAILABLE = True
except ImportError:
    YOUTUBE_API_AVAILABLE = False

try:
    import spotipy
    from spotipy.cache_handler import MemoryCacheHandler
    from spotipy.oauth2 import SpotifyClientCredentials, SpotifyOAuth
    SPOTIFY_AVAILABLE = True
except ImportError:
    SPOTIFY_AVAILABLE = False

log = logging.getLogger("red.tidalplayerexp")

__red_end_user_data_statement__ = (
    "This cog stores Tidal and Spotify OAuth credentials globally for the bot owner. "
    "Queue requester IDs, SoundCloud private share tokens, and signed Discord attachment URLs are temporarily held in memory. "
    "They are cleared on track end or cog unload; attachment URLs also have bounded expiry. No songs are saved to disk."
)


def _base_title(title: Any) -> str:
    """Return a title without its parenthesised version suffix.

    Tidal names a version "Song (Live at ...)"; the song itself is the part
    before the parenthesis.
    """
    return normalize_identity_text(str(title or "").split("(")[0])


def _first_image_url(images: Any) -> str | None:
    """First usable URL from a provider image list, tolerating odd payloads."""
    if not isinstance(images, list):
        return None
    for entry in images:
        if isinstance(entry, dict):
            url = entry.get("url")
        else:
            url = entry
        if isinstance(url, str) and url:
            return url
    return None


async def _delete_message_safe(message: discord.Message) -> None:
    """Delete a Discord message, silently ignoring all expected errors."""
    try:
        await message.delete()
    except (discord.HTTPException, discord.Forbidden, discord.NotFound):
        pass

INTERACTIVE_TIMEOUT = 30
BATCH_UPDATE_INTERVAL = 10
PROGRESS_EDIT_RATELIMIT = 1.5
COG_LOAD_TIMEOUT = 90.0
TPL_LIST_PAGE_SIZE = 15
SEARCH_BATCH_SIZE = 8
CONTROLLER_REFRESH_COOLDOWN = 3.0   # seconds between background-only controller edits
CONTROLLER_PROGRESS_INTERVAL = 10.0  # seconds between live progress bar refreshes
QUEUED_EMBED_DELETE_DELAY = 60.0    # Keep queue confirmations visible without cluttering chat.
RECOMMENDATION_SEARCH_CONCURRENCY = 1  # Leave Tidal API capacity for playback requests.
RECOMMENDATION_LOOKUP_CONCURRENCY = 2  # Reserve at least one Tidal API slot for foreground commands.
LASTFM_REQUEST_TIMEOUT = 20.0
RECENT_TRACK_HISTORY = 50
SPOTIFY_REDIRECT_URI = "http://127.0.0.1:2402/callback"
SPOTIFY_OAUTH_SCOPE = "playlist-read-private playlist-read-collaborative"
YOUTUBE_MATCH_TIMEOUT = 8.0
PROVIDER_RETRY_COOLDOWN = 60.0  # Lazy re-init backoff after a failed provider build.


def _secret_digest(value: object) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def _spotify_fingerprint(tokens: "Mapping[str, str]") -> Tuple[str, str, str]:
    """Identify an applied token set via SHA-256 digests (no raw secrets)."""
    return (
        _secret_digest(tokens.get("client_id")),
        _secret_digest(tokens.get("client_secret")),
        _secret_digest(tokens.get("refresh_token")),
    )


def _spotify_item_to_query(item: dict) -> NormalizedCandidate:
    track = item.get("item") or item.get("track") or {}
    return _spotify_album_item_to_query(track)


def _spotify_album_item_to_query(item: dict) -> NormalizedCandidate:
    isrc = (item.get("external_ids") or {}).get("isrc")
    artists = tuple(a["name"] for a in item.get("artists", []) if isinstance(a.get("name"), str) and a["name"])
    duration = item.get("duration_ms")
    return NormalizedCandidate(str(item.get("name") or ""), artists,
        isrc=isrc if isinstance(isrc, str) else None,
        duration=int(duration / 1000) if isinstance(duration, (int, float)) and duration > 0 else None,
        source="spotify")


# TidalHandler, SpotifyLoginError, SpotifyCallbackModal, SpotifyLoginView, and
# TrackSelectView live in dedicated modules and are re-exported above for
# backwards compatibility.


class TidalPlayerExp(PlaybackCommands, commands.Cog):
    """Play music from Tidal with full metadata support."""

    __slots__ = (
        "bot", "config", "tidal", "sp", "yt", "_tasks", "_guild_locks",
        "_cancel_events", "_last_progress_edit", "_initialized", "_current_meta", "backend", "tokens",
        "_controller_messages", "_playback_channels", "_controller_meta", "_recent_track_ids",
        "_recent_track_signatures", "_autoplay_tasks",
        "_recommendation_cache", "_recommendation_tasks", "_recommendation_task_sources",
        "_controller_recommendation_tasks", "_progress_tasks", "_controller_last_refresh", "_current_entries",
        "_recommendation_lookup_slots", "_lastfm_session", "youtube_resolver", "source_factory", "_closing", "_guild_generations",
        "_persistent_view", "_controller_views", "_controller_locks", "_stop_generations", "public_audio_resolver",
        "_spotify_auth_manager", "_spotify_refresh_token", "_spotify_fingerprint", "_spotify_retry_after",
        "_spotify_login_states", "_youtube_retry_after", "_youtube_key_fingerprint",
        "_youtube_build_lock",
        "_spotify_login_views", "_spotify_commit_lock", "_pending_spotify_token_info",
        "_admission_generations", "_autoplay_cache", "_queue_views",
        "_ext_executor", "_ext_executor_slots",
        "runtime", "attachment_resolver",
    )

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=COG_IDENTIFIER, force_registration=True)
        self.config.register_global(**GLOBAL_DEFAULTS)
        self.config.register_guild(**GUILD_DEFAULTS)
        self.tokens = TokenService(TokenRepository(self.config))
        self.tidal = TidalHandler(bot, self.tokens)
        self.runtime = ManagedRuntime(cog_data_path(self) / "native-runtime")
        self.youtube_resolver = YouTubeResolver(deno_locator=self._native_deno_path)
        self.public_audio_resolver = PublicAudioResolver(self.youtube_resolver)
        self.attachment_resolver = AttachmentResolver()
        self.source_factory = FFmpegSourceFactory(locator=self._native_ffmpeg_path)
        resolver = CompositeSourceResolver(
            TidalSourceResolver(self.tidal), self.youtube_resolver,
            public_audio=self.public_audio_resolver,
            attachments=self.attachment_resolver,
        )
        self.backend = NativePlaybackBackend(bot, resolver, self.source_factory, self)
        self._closing = False
        self._guild_generations: Dict[int, int] = defaultdict(int)
        self._admission_generations: Dict[int, int] = defaultdict(int)
        self._stop_generations: Dict[int, int] = defaultdict(int)
        self._autoplay_cache: Dict[int, bool] = {}
        self._queue_views: WeakSet[QueueView] = WeakSet()
        self._ext_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tidal_ext_io")
        self._ext_executor_slots = asyncio.BoundedSemaphore(2)
        self._current_entries: Dict[int, PlaybackEntry] = {}
        self.sp: Optional[Any] = None
        self._spotify_auth_manager: Optional[Any] = None
        self._spotify_refresh_token: Optional[str] = None
        self._spotify_fingerprint: Optional[Tuple[str, str, str]] = None
        self._spotify_retry_after = 0.0
        self._spotify_login_states: Dict[int, Tuple[str, float]] = {}
        self._spotify_login_views: Dict[int, SpotifyLoginView] = {}
        self._spotify_commit_lock = asyncio.Lock()
        self._pending_spotify_token_info: dict[str, Any] | None = None
        self.yt: Optional[Any] = None
        self._youtube_retry_after = 0.0
        # Identifies the API key the installed client was built with, and its
        # build lock serializes rebuilds so a stale one cannot clobber a newer.
        self._youtube_key_fingerprint = None
        self._youtube_build_lock = asyncio.Lock()
        self._tasks: Set[asyncio.Task] = set()
        self._guild_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._cancel_events: Dict[int, asyncio.Event] = {}
        self._last_progress_edit: Dict[int, float] = {}
        self._current_meta: Dict[int, TrackMeta] = {}
        self._controller_messages: Dict[int, discord.Message] = {}
        self._persistent_view: PlayerControllerView | None = None
        self._controller_views: Dict[int, PlayerControllerView] = {}
        self._controller_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._playback_channels: Dict[int, discord.abc.Messageable] = {}
        self._controller_meta: Dict[int, TrackMeta] = {}
        self._recent_track_ids: Dict[int, Deque[str]] = defaultdict(
            lambda: deque(maxlen=RECENT_TRACK_HISTORY)
        )
        self._recent_track_signatures: Dict[int, Deque[str]] = defaultdict(
            lambda: deque(maxlen=RECENT_TRACK_HISTORY)
        )
        self._autoplay_tasks: Dict[int, asyncio.Task[None]] = {}
        self._recommendation_cache: Dict[int, Tuple[str, List[Any]]] = {}
        self._recommendation_tasks: Dict[int, asyncio.Task[List[Any]]] = {}
        self._recommendation_task_sources: Dict[int, str] = {}
        self._controller_recommendation_tasks: Dict[int, asyncio.Task[None]] = {}
        self._progress_tasks: Dict[int, asyncio.Task[None]] = {}
        self._controller_last_refresh: Dict[int, float] = {}


        self._recommendation_lookup_slots = asyncio.Semaphore(RECOMMENDATION_LOOKUP_CONCURRENCY)
        self._lastfm_session: aiohttp.ClientSession | None = None
        self._initialized: bool = False

    def _native_ffmpeg_path(self) -> str:
        """Respect an administrator override, then use an explicitly repaired runtime."""
        if os.environ.get("IMAGEIO_FFMPEG_EXE"):
            return _default_ffmpeg_locator()
        return self.runtime.locate("ffmpeg") or _default_ffmpeg_locator()

    def _native_deno_path(self) -> str:
        """Find Deno without downloading or changing Downloader's libraries."""
        return self.runtime.locate("deno") or _deno_path()

    async def _run_ext_blocking(self, func: Callable[[], Any], timeout: float = 15.0) -> Any:
        """Run Spotify/YouTube Data API calls on an isolated executor so Tidal is never starved."""
        if getattr(self.tidal._run_blocking, "__func__", None) is not _ORIGINAL_TIDAL_RUN_BLOCKING:
            return await self.tidal._run_blocking(func, timeout=timeout)
        if timeout <= 0:
            raise asyncio.TimeoutError
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        await asyncio.wait_for(self._ext_executor_slots.acquire(), timeout=timeout)
        remaining = deadline - loop.time()
        if remaining <= 0:
            self._ext_executor_slots.release()
            raise asyncio.TimeoutError
        try:
            future = loop.run_in_executor(self._ext_executor, func)
        except BaseException:
            self._ext_executor_slots.release()
            raise

        def _completed(completed: asyncio.Future[Any]) -> None:
            self._ext_executor_slots.release()
            if not completed.cancelled():
                completed.exception()

        future.add_done_callback(_completed)
        return await _await_detached(future, timeout=remaining)

    async def cog_load(self) -> None:
        """Initialize with a deadline and unwind even before Red owns the cog."""
        stage = "conflict check"
        try:
            async with asyncio.timeout(COG_LOAD_TIMEOUT):
                if self.bot.get_cog("Audio") is not None or self.bot.get_cog("TidalPlayer") is not None:
                    raise commands.UserFeedbackCheckFailure(
                        "Unload Audio and the original TidalPlayer before loading TidalPlayerExp."
                    )
                stage = "voice runtime initialization"
                log.info("TidalPlayerExp startup: %s", stage)
                await asyncio.to_thread(initialize_voice_runtime)
                stage = "native runtime cleanup"
                log.info("TidalPlayerExp startup: %s", stage)
                try:
                    await self.runtime.cleanup(protected_paths=())
                except RuntimeRepairError as error:
                    log.warning("Native runtime cleanup deferred (%s)", error.code)
                stage = "config migration"
                log.info("TidalPlayerExp startup: %s", stage)
                await self._migrate_config()
                stage = "provider initialization"
                log.info("TidalPlayerExp startup: %s", stage)
                await self._initialize_apis()
                stage = "controller registration"
                log.info("TidalPlayerExp startup: %s", stage)
                self._persistent_view = PlayerControllerView(self)
                self.bot.add_view(self._persistent_view)
                self.tidal.start_refresh_loop()
                self._initialized = True
        except BaseException as error:
            # discord.py calls cog_load before its command-registration rollback.
            # A failed/cancelled load therefore has to release its own resources.
            log.warning("TidalPlayerExp startup failed during %s (%s)", stage, type(error).__name__)
            try:
                await self.cog_unload()
            except Exception as cleanup_error:
                _log_provider_failure("TidalPlayerExp", "failed-load cleanup", cleanup_error)
            if isinstance(error, TimeoutError):
                raise commands.UserFeedbackCheckFailure(
                    f"TidalPlayerExp startup timed out during {stage}. Check the bot logs."
                ) from None
            raise

    async def _migrate_config(self) -> None:
        try:
            version = await self.config._schema_version()
            if version is None or version < SCHEMA_VERSION:
                await self.config.clear_raw("spotify_client_id")
                await self.config.clear_raw("spotify_client_secret")
                await self.config.clear_raw("youtube_api_key")
                await self.config._schema_version.set(SCHEMA_VERSION)
                log.info("TidalPlayerExp: config migrated to schema v%s (cleared legacy API keys)", SCHEMA_VERSION)
        except Exception as error:
            log.warning("Config migration check failed (non-fatal; %s)", type(error).__name__)

    async def cog_unload(self) -> None:
        self._closing = True
        self._initialized = False
        log.info("TidalPlayerExp shutdown: stopping background tasks")
        for ev in self._cancel_events.values():
            ev.set()
        tasks = {
            *self._tasks,
            *self._autoplay_tasks.values(),
            *self._recommendation_tasks.values(),
            *self._controller_recommendation_tasks.values(),
            *self._progress_tasks.values(),
        }
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._close_lastfm_session()
        for resource, cleanup in (
            ("Tidal", self.tidal.unload),
            ("Native runtime repair", self.runtime.close),
            ("Native voice", self.backend.close),
        ):
            log.info("TidalPlayerExp shutdown: %s", resource)
            try:
                await cleanup()
            except Exception as error:
                _log_provider_failure(resource, "cog unload", error)

        for guild_id in tuple(self._controller_views):
            self._stop_controller_view(guild_id)
        for qview in tuple(self._queue_views):
            qview.stop()
        self._queue_views.clear()
        if self._persistent_view is not None:
            self._persistent_view.stop()
            self._persistent_view = None
        self._ext_executor.shutdown(wait=False, cancel_futures=True)

        self.sp = None
        self._spotify_auth_manager = None
        self._spotify_refresh_token = None
        self._spotify_fingerprint = None
        self._spotify_retry_after = 0.0
        self._spotify_login_states.clear()
        for view in self._spotify_login_views.values():
            view.stop()
        self._spotify_login_views.clear()
        self.yt = None
        self._youtube_key_fingerprint = None
        self._youtube_retry_after = 0.0
        self._tasks.clear()
        self._guild_locks.clear()
        self._controller_locks.clear()
        self._guild_generations.clear()
        self._admission_generations.clear()
        self._stop_generations.clear()
        self._autoplay_cache.clear()
        self._cancel_events.clear()
        self._autoplay_tasks.clear()
        self._recommendation_tasks.clear()
        self._recommendation_task_sources.clear()
        self._controller_recommendation_tasks.clear()
        self._recommendation_cache.clear()
        self._controller_messages.clear()
        self._playback_channels.clear()
        self._controller_meta.clear()
        self._recent_track_ids.clear()
        self._recent_track_signatures.clear()
        self._current_meta.clear()
        self._current_entries.clear()
        self._last_progress_edit.clear()
        self._controller_last_refresh.clear()
        log.info("TidalPlayerExp cog unloaded")

    async def _close_lastfm_session(self) -> None:
        """Close the reusable Last.fm HTTP session during cog unload."""
        session = self._lastfm_session
        self._lastfm_session = None
        if session is None or session.closed:
            return
        try:
            await session.close()
        except Exception as error:
            _log_provider_failure("Last.fm", "session close", error)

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

    def _guild_lock(self, guild_id: int) -> asyncio.Lock:
        """Return the guild's playback lock.

        The lock is dropped only when no coroutine holds it, so removing a
        guild can never hand a second lock to a waiting caller while the
        first one is still in use.
        """
        lock = self._guild_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._guild_locks[guild_id] = lock
        return lock

    def _claim_batch(self, guild_id: int) -> asyncio.Event | None:
        existing = self._cancel_events.get(guild_id)
        # A set event belongs to a batch that was already cancelled and whose
        # owner may still be winding down; a new import may take the slot now.
        # The old owner's release is identity-checked, so it cannot drop the
        # replacement claim.
        if existing is not None and not existing.is_set():
            return None
        event = asyncio.Event()
        self._cancel_events[guild_id] = event
        return event

    def _release_batch(self, guild_id: int, event: asyncio.Event) -> None:
        if self._cancel_events.get(guild_id) is event:
            self._cancel_events.pop(guild_id, None)

    async def _activate_controller_view(
        self,
        guild_id: int,
        view: PlayerControllerView,
        operation: Callable[[PlayerControllerView], Awaitable[Any]],
        *, still_current: Callable[[], Awaitable[bool]] | None = None,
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
        *, still_current: Callable[[], Awaitable[bool]] | None = None,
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
                # Retire the replaced view only when it lives on another
                # message. Both views use the same custom ids, so stopping a
                # view that shares the message would unregister the new
                # view's controls and leave the panel inert.
                previous.stop()
            return result
        finally:
            if not published:
                view.stop()

    @staticmethod
    def _classify_command_error(ns: Any, error: BaseException, label: str | None = None) -> Tuple[str, bool, str]:
        if isinstance(error, ns.CommandOnCooldown):
            return f"This command is on cooldown. Try again in {error.retry_after:.1f}s.", False, ""
        if isinstance(error, ns.BotMissingPermissions):
            return "I am missing the required permissions to run this command.", False, ""
        if isinstance(error, ns.MissingPermissions):
            return "You do not have permission to run this command.", False, ""
        feedback_cls = getattr(ns, "UserFeedbackCheckFailure", None)
        if isinstance(feedback_cls, type) and feedback_cls is not Exception and isinstance(error, feedback_cls):
            return getattr(error, "message", None) or str(error) or "You cannot run this command right now.", False, ""
        no_private_cls = getattr(ns, "NoPrivateMessage", None)
        if isinstance(no_private_cls, type) and isinstance(error, no_private_cls):
            return "This command cannot be used in direct messages.", False, ""
        disabled_cls = getattr(ns, "DisabledCommand", None)
        if isinstance(disabled_cls, type) and isinstance(error, disabled_cls):
            return (f"The command `{label}` is disabled." if label else "That command is disabled."), False, ""
        user_input_cls = getattr(ns, "UserInputError", None)
        if isinstance(user_input_cls, type) and isinstance(error, user_input_cls):
            return "Invalid argument or missing required value. Check this command's help for the expected values.", False, ""
        if isinstance(error, ns.CheckFailure):
            return "You cannot run this command right now.", False, ""
        invoke_error_cls = getattr(ns, "CommandInvokeError", None)
        if isinstance(invoke_error_cls, type) and isinstance(error, invoke_error_cls):
            original = getattr(error, "original", error)
            return "An unexpected error occurred. Please try again later.", True, type(original).__name__
        return "An unexpected error occurred. Please try again later.", True, type(error).__name__

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        cmd_name = getattr(ctx, "command", None)
        msg, should_log, err_type = self._classify_command_error(commands, error, str(cmd_name) if cmd_name else None)
        if should_log:
            log.error("Unhandled error in command %s (%s)", cmd_name, err_type)
        try:
            await ctx.send(embed=_error_embed(msg))
        except (discord.HTTPException, discord.Forbidden, discord.NotFound):
            pass

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        """This cog does not persist data tied to Discord user IDs."""
        return None

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        async def _respond(msg: str) -> None:
            # The token can expire between the handler failing and the notice;
            # a stale token is not worth masking the original error over.
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(embed=_error_embed(msg), ephemeral=True)
                else:
                    await interaction.followup.send(embed=_error_embed(msg), ephemeral=True)
            except (discord.HTTPException, discord.Forbidden, discord.NotFound):
                pass

        msg, should_log, err_type = self._classify_command_error(app_commands, error)
        if should_log:
            log.error("Unhandled error in app command %s (%s)", interaction.command, err_type)
        await _respond(msg)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        guild_id = guild.id
        self._stop_generations[guild_id] += 1
        cancel_event = self._cancel_events.pop(guild_id, None)
        if cancel_event is not None:
            cancel_event.set()
        self._cancel_guild_background_tasks(guild_id)
        async with self._controller_lock(guild_id):
            self._stop_controller_view(guild_id)
            message = self._controller_messages.pop(guild_id, None)
            self._playback_channels.pop(guild_id, None)
            self._controller_meta.pop(guild_id, None)
            self._current_meta.pop(guild_id, None)
            self._controller_last_refresh.pop(guild_id, None)
            self._current_entries.pop(guild_id, None)
        self._recent_track_ids.pop(guild_id, None)
        self._recent_track_signatures.pop(guild_id, None)
        self._autoplay_cache.pop(guild_id, None)
        self._guild_generations[guild_id] += 1
        # This handler also runs for a voice disconnect or channel move, where the
        # guild is still joined and a later request must keep seeing a bumped
        # counter. Only drop the counters once the bot actually leaves: nothing can
        # still reference this guild id, and keeping them leaks one entry per guild.
        if self.bot.get_guild(guild_id) is None:
            self._stop_generations.pop(guild_id, None)
            self._guild_generations.pop(guild_id, None)
            self._admission_generations.pop(guild_id, None)
        try:
            await self.backend.close_guild(guild_id)
        except PlaybackUnavailable:
            # Voice disposal can fail while the guild is going away; the panel
            # must still be dropped so it does not keep dead buttons.
            log.debug("Could not close voice backend for guild %s", guild_id)
        finally:
            if message is not None:
                # A voice move/disconnect still leaves the text panel visible; drop
                # it instead of abandoning a message with dead buttons.
                await _delete_message_safe(message)

    @commands.Cog.listener()
    async def on_cog_add(self, cog: commands.Cog) -> None:
        if self._closing:
            return
        if getattr(cog, "qualified_name", None) in {"Audio", "TidalPlayer"}:
            for guild in self.bot.guilds:
                gid = guild.id
                if (
                    gid not in self._controller_messages
                    and gid not in self._current_entries
                    and gid not in self._cancel_events
                    and await self.backend.get(gid) is None
                ):
                    continue
                try:
                    await self.on_guild_remove(guild)
                except Exception as error:
                    _log_provider_failure("Native voice", "guild cleanup", error)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: Any, after: Any) -> None:
        if member.id != getattr(self.bot.user, "id", None) or before.channel is None:
            return
        if after.channel is None:
            await self.on_guild_remove(member.guild)
            return
        session = await self.backend.get(member.guild.id)
        if session is not None and after.channel.id != session.snapshot().channel_id:
            await self.on_guild_remove(member.guild)

    async def _entry_is_current(self, guild_id: int, entry_id: str) -> bool:
        if self._closing:
            return False
        session = await self.backend.get(guild_id)
        current = session.snapshot().current if session is not None else None
        return current is not None and current.entry_id == entry_id

    async def track_started(self, guild_id: int, entry: PlaybackEntry) -> None:
        """Publish the effective entry only after playback actually starts."""
        if not await self._entry_is_current(guild_id, entry.entry_id):
            return
        previous = self._current_entries.get(guild_id)
        if previous is not None and previous.entry_id == entry.entry_id:
            return
        if previous is not None and entry.replaces_entry_id == previous.entry_id:
            # Seeking/rebuffering is not a new song. Update the existing panel
            # in place without reposting or disturbing recommendations/history.
            self._current_entries[guild_id] = entry
            self._current_meta[guild_id] = entry.meta
            self._controller_meta[guild_id] = entry.meta
            self._cancel_controller_progress(guild_id)
            await self._refresh_controller(guild_id, force=True)
            session = await self.backend.get(guild_id)
            if (
                session is not None
                and not session.snapshot().paused
                and await self._entry_is_current(guild_id, entry.entry_id)
                and guild_id in self._controller_messages
            ):
                self._schedule_controller_progress(guild_id)
            return
        self._guild_generations[guild_id] += 1
        self._cancel_guild_background_tasks(guild_id)
        self._current_entries[guild_id] = entry
        self._current_meta[guild_id] = entry.meta
        self._controller_meta[guild_id] = entry.meta
        self._remember_track(guild_id, entry.meta)
        published = await self._resend_controller_for_track_start(guild_id=guild_id)
        if await self._entry_is_current(guild_id, entry.entry_id):
            self._schedule_controller_recommendations(guild_id)
            if published:
                session = await self.backend.get(guild_id)
                if session is not None and not session.snapshot().paused:
                    self._schedule_controller_progress(guild_id)

    async def track_failed(self, guild_id: int, entry: PlaybackEntry, reason: str) -> None:
        """One sanitized error; the session owns advancement."""
        if self._closing:
            return
        channel = self._playback_channels.get(guild_id)
        if channel is not None:
            session = await self.backend.get(guild_id)
            snapshot = session.snapshot() if session is not None else None
            message = "Could not start this track. It was skipped."
            if snapshot is not None and snapshot.halted:
                message = "Playback halted after three consecutive failures. "
                message += (
                    f"{len(snapshot.queued)} waiting track(s) remain. Check setup doctor, then use retry or stop."
                    if snapshot.queued else "Check setup doctor before trying play again."
                )
            try:
                await channel.send(embed=_error_embed(message), allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                log.debug("Could not send playback failure in guild %s", guild_id)

    async def queue_ended(self, guild_id: int, previous: PlaybackEntry | None) -> None:
        if self._closing:
            return
        session = await self.backend.get(guild_id)
        if session is None:
            return
        snapshot = session.snapshot()
        if snapshot.current or snapshot.queued:
            return
        generation = self._guild_generations[guild_id]
        rec_task = self._controller_recommendation_tasks.pop(guild_id, None)
        if rec_task is not None and not rec_task.done():
            rec_task.cancel()
        self._cancel_controller_progress(guild_id)
        message = self._controller_messages.pop(guild_id, None)
        self._stop_controller_view(guild_id)
        self._current_entries.pop(guild_id, None)
        self._current_meta.pop(guild_id, None)
        self._controller_meta.pop(guild_id, None)
        if message is not None:
            await _delete_message_safe(message)
        if previous is not None and generation == self._guild_generations[guild_id] and not self._closing:
            self._schedule_autoplay(guild_id, previous, generation)

    async def check_ready(self, ctx: commands.Context) -> bool:
        if not self._initialized:
            await ctx.send(embed=_error_embed(Messages.ERROR_STILL_LOADING))
            return False
        if not TIDALAPI_AVAILABLE:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TIDALAPI))
            return False
        if not await self.tidal.is_logged_in():
            await ctx.send(embed=_error_embed(Messages.ERROR_NOT_AUTHENTICATED))
            return False
        return True

    async def _initialize_apis(self) -> None:
        t0 = asyncio.get_running_loop().time()
        snapshot = await self.tokens.restore()
        creds = snapshot.as_mapping() if snapshot else {}
        results = await asyncio.gather(
            self.tidal.initialize(creds),
            self._initialize_spotify(),
            self._initialize_youtube(),
            return_exceptions=True,
        )
        for name, r in zip(["Tidal", "Spotify", "YouTube"], results):
            if isinstance(r, Exception):
                _log_provider_failure(name, "initialization", r)
        elapsed = asyncio.get_running_loop().time() - t0
        log.info("TidalPlayerExp providers initialized in %.2fs", elapsed)

    async def _initialize_spotify(
        self, *, tokens: Mapping[str, str] | None = None, retry_if_missing: bool = False,
    ) -> None:
        async with self._spotify_commit_lock:
            if tokens is not None and self.sp is not None and (
                self._spotify_fingerprint == _spotify_fingerprint(tokens)
                or self._spotify_fingerprint == (
                    str(tokens.get("client_id") or ""),
                    str(tokens.get("client_secret") or ""),
                    str(tokens.get("refresh_token") or ""),
                )
            ):
                # Persisting a rotated refresh token notifies this cog as well;
                # rebuilding for our own write would blank the live client.
                return
            if retry_if_missing:
                if self.sp is not None or self._closing:
                    return
                now = asyncio.get_running_loop().time()
                if now < self._spotify_retry_after:
                    return
                self._spotify_retry_after = now + PROVIDER_RETRY_COOLDOWN
            await self._initialize_spotify_locked()
            if retry_if_missing and self.sp is not None:
                self._spotify_retry_after = 0.0

    async def _initialize_spotify_locked(self) -> None:
        """Build a fresh client, then swap it in; readers never see a half state."""
        initial_token_info = self._pending_spotify_token_info
        if not SPOTIFY_AVAILABLE:
            self._apply_spotify(None, None, None, _spotify_fingerprint({}))
            return
        tokens = await self.bot.get_shared_api_tokens("spotify")
        cid = tokens.get("client_id")
        csec = tokens.get("client_secret")
        if not cid or not csec:
            self._apply_spotify(None, None, None, _spotify_fingerprint({}))
            return
        client: Any | None = None
        oauth: Any | None = None
        refresh_token: str | None = None
        stored_refresh_token = tokens.get("refresh_token")
        if (
            initial_token_info is not None
            and stored_refresh_token
            and stored_refresh_token == str(initial_token_info.get("refresh_token") or "")
        ):
            try:
                oauth = self._new_spotify_oauth(cid, csec, token_info=initial_token_info)
                client = await self._run_ext_blocking(
                    lambda: spotipy.Spotify(auth_manager=oauth, requests_timeout=15.0),
                    timeout=15.0,
                )
                refresh_token = str(initial_token_info["refresh_token"])
            except Exception as error:
                _log_provider_failure("Spotify", "OAuth session activate", error)
                client = None
                oauth = None
                refresh_token = None
        elif stored_refresh_token:
            # Isolate OAuth restore so a revoked user token falls back to client credentials.
            try:
                token_info = {
                    "access_token": "",
                    "refresh_token": stored_refresh_token,
                    "expires_at": 0,
                    "scope": SPOTIFY_OAUTH_SCOPE,
                }
                oauth = self._new_spotify_oauth(cid, csec, token_info=token_info)
                validated = await self._run_ext_blocking(
                    lambda: oauth.validate_token(token_info),
                    timeout=15.0,
                )
                if isinstance(validated, dict) and validated.get("refresh_token"):
                    client = await self._run_ext_blocking(
                        lambda: spotipy.Spotify(auth_manager=oauth, requests_timeout=15.0),
                        timeout=15.0,
                    )
                    refresh_token = str(validated["refresh_token"])
                    if refresh_token != stored_refresh_token:
                        await self.bot.set_shared_api_tokens(
                            "spotify", refresh_token=refresh_token,
                        )
            except Exception as error:
                _log_provider_failure("Spotify", "OAuth session restore", error)
                client = None
                oauth = None
                refresh_token = None
        if client is None:
            oauth = None
            try:
                client = await self._run_ext_blocking(
                    lambda: spotipy.Spotify(
                        client_credentials_manager=SpotifyClientCredentials(
                            cid, csec, cache_handler=MemoryCacheHandler(),
                        ),
                        requests_timeout=15.0,
                    ),
                    timeout=15.0,
                )
            except Exception as error:
                _log_provider_failure("Spotify", "client initialization", error)
                client = None
        if self._closing:
            return
        applied_token = refresh_token if refresh_token is not None else str(stored_refresh_token or "")
        self._apply_spotify(client, oauth, refresh_token, _spotify_fingerprint({"client_id": cid, "client_secret": csec, "refresh_token": applied_token}))

    def _apply_spotify(
        self,
        client: Any | None,
        manager: Any | None,
        refresh_token: str | None,
        fingerprint: Tuple[str, str, str],
    ) -> None:
        """Swap the Spotify client in one assignment each; never mid-build."""
        self.sp = client
        self._spotify_auth_manager = manager
        self._spotify_refresh_token = refresh_token
        self._spotify_fingerprint = fingerprint

    async def _spotify_ready(self) -> bool:
        """Retry a failed Spotify build lazily, with a cooldown, on first use."""
        if self.sp is not None:
            return True
        await self._initialize_spotify(retry_if_missing=True)
        return self.sp is not None

    async def _youtube_ready(self) -> bool:
        """Retry a failed YouTube build lazily, with a cooldown, on first use."""
        if self.yt is not None:
            return True
        await self._initialize_youtube(retry_if_missing=True)
        return self.yt is not None

    @staticmethod
    def _parse_spotify_callback(callback_url: str, expected_state: str) -> str:
        try:
            parsed = urlsplit(callback_url.strip())
            is_expected_redirect = (
                parsed.scheme == "http"
                and parsed.hostname == "127.0.0.1"
                and parsed.port == 2402
                and parsed.path == "/callback"
                and parsed.username is None
                and parsed.password is None
            )
        except ValueError:
            raise SpotifyLoginError("Invalid Spotify redirect URL.") from None
        if not is_expected_redirect:
            raise SpotifyLoginError("Invalid Spotify redirect URL.")

        query = parse_qs(parsed.query, keep_blank_values=True)
        if query.get("error"):
            raise SpotifyLoginError("Spotify authorization was denied.")
        states = query.get("state", [])
        if len(states) != 1 or not secrets.compare_digest(states[0], expected_state):
            raise SpotifyLoginError("Invalid Spotify OAuth state.")
        codes = query.get("code", [])
        if len(codes) != 1 or not codes[0]:
            raise SpotifyLoginError(
                "Spotify callback did not include an authorization code."
            )
        return codes[0]

    @staticmethod
    def _new_spotify_oauth(
        client_id: str,
        client_secret: str,
        *,
        state: Optional[str] = None,
        token_info: Optional[dict] = None,
    ) -> Any:
        return SpotifyOAuth(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=SPOTIFY_REDIRECT_URI,
            state=state,
            scope=SPOTIFY_OAUTH_SCOPE,
            open_browser=False,
            requests_timeout=15.0,
            cache_handler=MemoryCacheHandler(token_info=token_info),
        )

    async def _begin_spotify_login(self, owner_id: int) -> Tuple[str, str]:
        tokens = await self.bot.get_shared_api_tokens("spotify")
        client_id = tokens.get("client_id")
        client_secret = tokens.get("client_secret")
        if not client_id or not client_secret:
            raise SpotifyLoginError("Spotify client credentials are not configured.")
        state = secrets.token_urlsafe(32)
        expires_at = asyncio.get_running_loop().time() + SPOTIFY_LOGIN_TTL
        oauth = self._new_spotify_oauth(
            client_id,
            client_secret,
            state=state,
        )
        self._spotify_login_states[owner_id] = (state, expires_at)
        return oauth.get_authorize_url(), state

    async def _complete_spotify_login(self, owner_id: int, callback_url: str) -> None:
        pending = self._spotify_login_states.get(owner_id)
        if pending is None:
            raise SpotifyLoginError("No Spotify login is pending.")
        state, expires_at = pending
        if asyncio.get_running_loop().time() >= expires_at:
            self._clear_spotify_login(owner_id)
            raise SpotifyLoginError("Spotify login expired. Start it again.")

        code = self._parse_spotify_callback(callback_url, state)
        tokens = await self.bot.get_shared_api_tokens("spotify")
        client_id = tokens.get("client_id")
        client_secret = tokens.get("client_secret")
        if not client_id or not client_secret:
            raise SpotifyLoginError("Spotify client credentials are not configured.")

        oauth = self._new_spotify_oauth(client_id, client_secret, state=state)
        token_info = await self._run_ext_blocking(
            lambda: oauth.get_access_token(code, as_dict=True, check_cache=False),
            timeout=20.0,
        )
        if not isinstance(token_info, dict) or not token_info.get("refresh_token"):
            raise SpotifyLoginError("Spotify did not return a refreshable token.")

        # Serialize persistence and activation with logout so an in-flight
        # credential write cannot restore authorization after logout returns.
        async with self._spotify_commit_lock:
            if self._closing or self._spotify_login_states.get(owner_id) != pending:
                raise SpotifyLoginError("Spotify login is no longer pending. Start it again.")
            if asyncio.get_running_loop().time() >= expires_at:
                self._clear_spotify_login(owner_id)
                raise SpotifyLoginError("Spotify login expired. Start it again.")

            self._clear_spotify_login(owner_id)
            await self.bot.set_shared_api_tokens(
                "spotify",
                refresh_token=str(token_info["refresh_token"]),
            )
            self._pending_spotify_token_info = token_info
            try:
                await self._initialize_spotify_locked()
            finally:
                self._pending_spotify_token_info = None
            if self._spotify_auth_manager is None or self.sp is None:
                raise RuntimeError("Spotify session could not activate after authorization.")

    def _clear_spotify_login(self, owner_id: int) -> None:
        self._spotify_login_states.pop(owner_id, None)
        view = self._spotify_login_views.pop(owner_id, None)
        if view is not None:
            view.stop()

    async def _run_spotify(
        self,
        operation: Callable[[Any], Any],
        *,
        timeout: float,
    ) -> Any:
        client = self.sp
        oauth = self._spotify_auth_manager
        if client is None:
            await self._initialize_spotify(retry_if_missing=True)
            client = self.sp
            oauth = self._spotify_auth_manager
        if client is None:
            raise RuntimeError("Spotify client is unavailable")
        result = await self._run_ext_blocking(
            lambda: operation(client),
            timeout=timeout,
        )

        if oauth is not None:
            try:
                async with self._spotify_commit_lock:
                    if self._closing or self.sp is not client or self._spotify_auth_manager is not oauth:
                        return result
                    token_info = oauth.cache_handler.get_cached_token()
                    if isinstance(token_info, dict) and token_info.get("refresh_token"):
                        refresh_token = str(token_info["refresh_token"])
                        if refresh_token != self._spotify_refresh_token:
                            await self.bot.set_shared_api_tokens(
                                "spotify",
                                refresh_token=refresh_token,
                            )
                            self._spotify_refresh_token = refresh_token
                            if self._spotify_fingerprint is not None:
                                # The write dispatches our own token listener;
                                # record it so the listener treats it as a no-op.
                                self._spotify_fingerprint = (
                                    self._spotify_fingerprint[0],
                                    self._spotify_fingerprint[1],
                                    _secret_digest(refresh_token),
                                )
            except Exception as error:
                _log_provider_failure("Spotify", "token persistence", error)
        return result

    async def _initialize_youtube(self, *, retry_if_missing: bool = False) -> None:
        # One build at a time, with tokens read as the build's own final view:
        # a concurrent token update can neither interleave two swaps nor let a
        # stale build replace a newer client.
        async with self._youtube_build_lock:
            if retry_if_missing:
                if self.yt is not None or self._closing:
                    return
                now = asyncio.get_running_loop().time()
                if now < self._youtube_retry_after:
                    return
                self._youtube_retry_after = now + PROVIDER_RETRY_COOLDOWN
            tokens = await self.bot.get_shared_api_tokens("youtube")
            key = tokens.get("api_key")
            fingerprint = f"key:{_secret_digest(key)}"
            if self.yt is not None and fingerprint == self._youtube_key_fingerprint:
                return
            client: Any | None = None
            if YOUTUBE_API_AVAILABLE and key:
                try:
                    from .providers.google_transport import IsolatedHttpRequest
                    client = await self._run_ext_blocking(
                        lambda: build("youtube", "v3", developerKey=key, cache_discovery=False,
                                      requestBuilder=IsolatedHttpRequest),
                        timeout=15.0,
                    )
                except Exception as error:
                    _log_provider_failure("YouTube", "client initialization", error)
            if self._closing:
                return
            self.yt = client
            self._youtube_key_fingerprint = fingerprint
            if retry_if_missing and client is not None:
                self._youtube_retry_after = 0.0

    @commands.Cog.listener()
    async def on_red_api_tokens_update(self, service_name: str, api_tokens: Dict[str, str]) -> None:
        if self._closing:
            # A shutdown must not rebuild and re-publish provider clients after
            # cog_unload cleared them.
            return
        if service_name == "spotify":
            await self._initialize_spotify(tokens=api_tokens)
        elif service_name == "youtube":
            await self._initialize_youtube()

    def _build_meta_sync(self, track: Any) -> TrackMeta:
        full_name = getattr(track, "full_name", None)
        name = full_name or getattr(track, "name", "Unknown") or "Unknown"
        artist_obj = getattr(track, "artist", None)
        artist = getattr(artist_obj, "name", "Unknown") if artist_obj else "Unknown"
        album_obj = getattr(track, "album", None)
        album = getattr(album_obj, "name", None) if album_obj else None
        duration = int(getattr(track, "duration", 0) or 0)
        quality = getattr(track, "audio_quality", "LOSSLESS") or "LOSSLESS"
        track_id = getattr(track, "id", None)
        is_video = getattr(track, "video_quality", None) is not None
        content_type = "video" if is_video else "track"
        share_url = make_tidal_url(content_type, track_id) if track_id else None
        meta: TrackMeta = {
            "title": name, "artist": artist, "album": album, "duration": duration,
            "quality": quality, "image": None, "share_url": share_url,
            "audio_resolution": None, "track_id": track_id,
        }
        try:
            if album_obj and hasattr(album_obj, "image"):
                meta["image"] = album_obj.image(dimensions=640)
            elif album_obj and hasattr(album_obj, "cover") and album_obj.cover:
                uuid = album_obj.cover.replace("-", "/")
                meta["image"] = f"https://resources.tidal.com/images/{uuid}/640x640.jpg"
        except Exception:
            pass
        return meta

    async def _extract_meta(self, track: Any) -> TrackMeta:
        return self._build_meta_sync(track)



    @staticmethod
    def _track_signature(title: Any, artist: Any) -> str:
        """Return a stable song identity across Tidal album/version IDs."""
        return recording_signature(title, artist)

    @classmethod
    def _meta_track_signature(cls, meta: TrackMeta | None) -> str:
        values = meta or {}
        return cls._track_signature(values.get("title"), values.get("artist"))

    @classmethod
    def _tidal_track_signature(cls, track: Any) -> str:
        return cls._track_signature(
            getattr(track, "full_name", None) or getattr(track, "name", None),
            getattr(getattr(track, "artist", None), "name", None),
        )

    @classmethod
    def _is_playing_song_version(cls, meta: TrackMeta | None, track: Any) -> bool:
        """Whether a suggestion is the playing song in another version.

        A live, remix or remastered recording of the song that is already
        playing is the same music, not a different song to suggest.
        """
        values = meta or {}
        current_title = _base_title(values.get("title"))
        current_artist = normalize_identity_text(values.get("artist"))
        if not current_title or not current_artist:
            return False
        candidate_title = _base_title(
            getattr(track, "name", None) or getattr(track, "full_name", None)
        )
        candidate_artist = normalize_identity_text(
            getattr(getattr(track, "artist", None), "name", None)
        )
        return (
            bool(candidate_title)
            and candidate_title == current_title
            and candidate_artist == current_artist
        )

    def _is_recent_autoplay_track(self, guild_id: int, track: Any) -> bool:
        track_id = str(getattr(track, "id", "") or "")
        signature = self._tidal_track_signature(track)
        recent_ids = self._recent_track_ids.get(guild_id, ())
        recent_sigs = self._recent_track_signatures.get(guild_id, ())
        return bool(
            (track_id and track_id in recent_ids)
            or (signature and signature in recent_sigs)
        )

    async def _is_current_or_queued_track(self, guild_id: int, track_id: str, signature: str) -> bool:
        session = await self.backend.get(guild_id)
        if session is None:
            return False
        snapshot = session.snapshot()
        return any(
            entry is not None and (
                (track_id and track_id == str(entry.meta.get("track_id") or ""))
                or (signature and signature == self._meta_track_signature(entry.meta))
            )
            for entry in (*snapshot.queued, snapshot.current)
        )

    def _format_duration(self, seconds: int) -> str:
        return format_duration(seconds)

    async def _get_session_for_guild(self, guild_id: int) -> PlaybackSession | None:
        return await self.backend.get(guild_id)

    async def _prepare_playback_session(self, ctx: commands.Context) -> PlaybackSession | None:
        if self._closing or ctx.guild is None:
            return None
        if request_is_cancelled(self, ctx):
            await ctx.send(embed=_error_embed("Playback request cancelled. Please try again."))
            return None
        stop_generation = self._stop_generations.get(ctx.guild.id, 0)
        channel = getattr(getattr(ctx.author, "voice", None), "channel", None)
        if channel is None:
            await ctx.send(embed=_error_embed("Join a voice channel first."))
            return None
        if self.bot.get_cog("Audio") is not None or self.bot.get_cog("TidalPlayer") is not None:
            await ctx.send(embed=_error_embed("Unload Audio and the original TidalPlayer before using native playback."))
            return None
        permissions = channel.permissions_for(ctx.guild.me)
        if not permissions.connect or not permissions.speak:
            await ctx.send(embed=_error_embed("I need Connect and Speak permissions in your voice channel."))
            return None
        session = await self.backend.get(ctx.guild.id)
        if session is not None and session.snapshot().channel_id != channel.id:
            await ctx.send(embed=_error_embed("Join my voice channel to queue music."))
            return None
        created_new = False
        try:
            async with self._guild_lock(ctx.guild.id):
                existing = await self.backend.get(ctx.guild.id)
                if existing is not None and existing.snapshot().channel_id != channel.id:
                    await ctx.send(embed=_error_embed("Join my voice channel to queue music."))
                    return None
                if existing is None and ctx.guild.voice_client is not None:
                    await ctx.send(embed=_error_embed("Another cog owns this server's voice connection."))
                    return None
                initial_volume = await self.config.guild(ctx.guild).volume() if existing is None else None
                created_new = existing is None
            session = await self.backend.connect(ctx.guild, channel)
            if type(initial_volume) is int and 0 <= initial_volume <= 150 and initial_volume != 100:
                await session.set_volume(initial_volume)
        except PlaybackUnavailable:
            await ctx.send(embed=_error_embed("Could not connect native voice. Check permissions and setup doctor."))
            return None
        if self._closing or stop_generation != self._stop_generations.get(ctx.guild.id, 0):
            if created_new:
                try:
                    await self.backend.close_guild(ctx.guild.id)
                except (AttributeError, PlaybackUnavailable):
                    pass
            await ctx.send(embed=_error_embed("Playback request cancelled. Please try again."))
            return None
        self._playback_channels[ctx.guild.id] = ctx.channel
        return session

    def _cancel_guild_background_tasks(self, guild_id: int) -> None:
        """Cancel provider work that is no longer useful after a guild stop/removal."""
        current_task = asyncio.current_task()
        for tasks in (
            self._autoplay_tasks,
            self._recommendation_tasks,
            self._controller_recommendation_tasks,
            self._progress_tasks,
        ):
            task = tasks.pop(guild_id, None)
            if task is not None and task is not current_task:
                task.cancel()
        self._recommendation_task_sources.pop(guild_id, None)
        self._recommendation_cache.pop(guild_id, None)

    @staticmethod
    def _tidal_entry(track: Any, meta: TrackMeta, requester_id: int | None, *, kind: SourceKind | None = None) -> PlaybackEntry:
        if kind is None:
            kind = SourceKind.TIDAL_VIDEO if getattr(track, "video_quality", None) is not None else SourceKind.TIDAL
        return PlaybackEntry(secrets.token_hex(12), SourceReference(kind, str(track.id)), None, meta, requester_id)

    async def _queue_resolved_chunk(
        self, ctx: commands.Context, session: PlaybackSession,
        resolved_chunk: List[Optional[Tuple[Any, TrackMeta]]], cancel_event: asyncio.Event,
    ) -> Tuple[int, int, str | None]:
        """Queue one resolved chunk; the third value is a stop reason or None."""
        queued = skipped = 0
        reason = None
        for result in resolved_chunk:
            if cancel_event.is_set() or self._closing or await self.backend.get(ctx.guild.id) is not session:
                reason = "cancelled"
                break
            if result is None:
                skipped += 1
                continue
            track, meta = result
            try:
                entry = self._tidal_entry(track, meta, ctx.author.id)
                accepted = await session.enqueue(entry)
            except (ValueError, PlaybackUnavailable):
                accepted = False
                reason = "cancelled"
            except (AttributeError, KeyError, TypeError):
                # One malformed provider item must not abort the whole import.
                skipped += 1
                continue
            else:
                reason = None if accepted else "capacity"
            if accepted:
                self._admission_generations[ctx.guild.id] += 1
                queued += 1
            else:
                cancel_event.set()
                break
        return queued, skipped, reason

    async def _admit_collection_entries(
        self,
        ctx: commands.Context,
        session: PlaybackSession,
        entries: AsyncIterable[PlaybackEntry | BaseException],
        *,
        guild_id: int,
        stop_generation: int,
        cancel: asyncio.Event,
        message: discord.Message,
        title: str,
        color: int,
        total: int,
    ) -> Tuple[int, int, bool, bool]:
        """Admit a collection import stream, reporting progress as it goes.

        Provider-specific fetching stays in the caller; this owns the shared
        cancellation, admission, progress and failure-counting rules so both
        collection importers behave the same way.
        """
        queued = skipped = processed = 0
        capacity_hit = False
        interrupted = False
        async for item in entries:
            if (cancel.is_set() or self._closing
                    or stop_generation != self._stop_generations[guild_id]
                    or await self.backend.get(guild_id) is not session):
                interrupted = True
                break
            if isinstance(item, BaseException):
                if not isinstance(item, Exception):
                    raise item
                # One unavailable provider item must not abort the import.
                skipped += 1
                processed += 1
            else:
                outcome = await self._admit_entry(
                    ctx, session, item, show_embed=False, stop_generation=stop_generation,
                )
                processed += 1
                if outcome != "queued":
                    capacity_hit = outcome == "capacity"
                    if capacity_hit:
                        skipped += 1
                    interrupted = True
                    break
                queued += 1
            if processed % SEARCH_BATCH_SIZE == 0:
                await self._edit_progress_message(message, discord.Embed(
                    title=title,
                    description=f"Queued {queued}/{total}. Skipped {skipped}.",
                    color=color,
                ))
        return queued, skipped, capacity_hit, interrupted

    async def _admit_entry(self, ctx: commands.Context, session: PlaybackSession, entry: PlaybackEntry, *, show_embed: bool = True, stop_generation: int | None = None) -> str:
        """Admit one entry; returns ``queued``, ``cancelled`` or ``capacity``."""
        if (self._closing or await self.backend.get(ctx.guild.id) is not session
                or request_is_cancelled(self, ctx)
                or (stop_generation is not None and stop_generation != self._stop_generations[ctx.guild.id])):
            if show_embed:
                await ctx.send(embed=_error_embed("Playback request cancelled or voice session changed. Please try again."))
            return "cancelled"
        snapshot = session.snapshot()
        was_waiting = snapshot.current is not None or bool(snapshot.queued)
        request = current_request(self, ctx)
        accepted = await session.enqueue(entry, next_up=True) if request is not None and request.next_up else await session.enqueue(entry)
        if not accepted:
            if show_embed:
                await ctx.send(embed=_error_embed("The queue is full or the voice session ended."))
            # Distinguish a full queue from a user cancellation: bulk imports
            # report the two very differently.
            return "capacity"
        self._admission_generations[ctx.guild.id] += 1
        self._playback_channels[ctx.guild.id] = ctx.channel
        next_up_changed = (not snapshot.queued) or (request is not None and request.next_up)
        if show_embed and (was_waiting or getattr(ctx, "interaction", None) is not None):
            try:
                message = await ctx.send(embed=make_queue_embed(entry.meta))
                if not self._closing:
                    task = asyncio.create_task(self._delete_after(message, QUEUED_EMBED_DELETE_DELAY))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
            except discord.HTTPException:
                log.debug("Could not send queued confirmation in guild %s", ctx.guild.id)
        if was_waiting and show_embed and next_up_changed:
            await self._refresh_controller(ctx.guild.id, force=True)
        return "queued"

    async def _load_and_queue_track(
        self, ctx: commands.Context, tidal_track: Any, show_embed: bool = True,
        *, session: PlaybackSession | None = None,
        kind: SourceKind | None = None,
    ) -> bool:
        stop_generation = self._stop_generations[ctx.guild.id]
        if request_is_cancelled(self, ctx):
            await ctx.send(embed=_error_embed("Playback request cancelled. Please try again."))
            return False
        if session is None:
            session = await self._prepare_playback_session(ctx)
        if session is None:
            return False
        meta = await self._extract_meta(tidal_track)
        if kind is SourceKind.TIDAL_VIDEO:
            meta["share_url"] = make_tidal_url("video", tidal_track.id)
        try:
            entry = self._tidal_entry(tidal_track, meta, ctx.author.id, kind=kind)
        except (TypeError, ValueError):
            await ctx.send(embed=_error_embed(Messages.ERROR_FETCH_FAILED))
            return False
        return (await self._admit_entry(ctx, session, entry, show_embed=show_embed, stop_generation=stop_generation)) == "queued"

    @staticmethod
    def _youtube_snippet_metadata(
        video_id: str, snippet: Any, *, duration: int | None = None,
    ) -> YouTubeVideoMetadata:
        if not isinstance(snippet, dict) or not isinstance(snippet.get("title"), str):
            raise ValueError("Invalid video metadata")
        title = snippet["title"].strip()
        channel = snippet.get("videoOwnerChannelTitle") or snippet.get("channelTitle")
        if channel is not None and not isinstance(channel, str):
            raise ValueError("Invalid video metadata")
        if not title or title.casefold() in YOUTUBE_SKIP_TITLES:
            raise ValueError("Unavailable video")
        thumbnail = None
        thumbnails = snippet.get("thumbnails")
        if isinstance(thumbnails, dict):
            for quality in ("maxres", "standard", "high", "medium", "default"):
                value = thumbnails.get(quality)
                if isinstance(value, dict) and isinstance(value.get("url"), str):
                    thumbnail = value["url"]
                    break
        return YouTubeVideoMetadata(video_id, title, channel, duration, thumbnail)

    async def _youtube_video_metadata(self, video_id: str) -> YouTubeVideoMetadata:
        reference = SourceReference(SourceKind.YOUTUBE, video_id)
        if await self._youtube_ready():
            try:
                response = await self.tidal._run_blocking(
                    self.yt.videos().list(part="snippet,contentDetails", id=video_id, maxResults=1).execute, timeout=15.0,
                )
                item = response["items"][0]
                return self._youtube_snippet_metadata(
                    video_id, item["snippet"],
                    duration=parse_youtube_api_duration(item.get("contentDetails", {}).get("duration")),
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                _log_provider_failure("YouTube", "metadata API", error)
        metadata = await self.youtube_resolver.fetch_metadata(reference)
        if metadata.title.casefold() in YOUTUBE_SKIP_TITLES:
            raise ValueError("Unavailable video")
        return metadata

    @staticmethod
    def _youtube_track_meta(video: YouTubeVideoMetadata) -> TrackMeta:
        return {
            "title": video.title, "artist": video.channel or "YouTube",
            "album": None, "duration": video.duration or 0, "quality": "YouTube audio",
            "image": video.thumbnail, "share_url": f"https://www.youtube.com/watch?v={video.video_id}",
            "audio_resolution": None, "track_id": None, "source": "YouTube",
        }

    async def _youtube_entry(self, video: YouTubeVideoMetadata, requester_id: int | None) -> PlaybackEntry:
        reference = SourceReference(SourceKind.YOUTUBE, video.video_id)
        meta = self._youtube_track_meta(video)
        try:
            async with asyncio.timeout(YOUTUBE_MATCH_TIMEOUT):
                if TIDALAPI_AVAILABLE and await self.tidal.is_logged_in():
                    results = await self.tidal.search(f"{video.title} {video.channel or ''}", filter_remixes=False)
                    match = select_confident_youtube_tidal_track(video.title, video.channel or "", results)
                    if match is not None:
                        tidal_meta = await self._extract_meta(match)
                        return PlaybackEntry(
                            secrets.token_hex(12), SourceReference(SourceKind.TIDAL, str(match.id)),
                            reference, tidal_meta, requester_id, fallback_meta=meta,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _log_provider_failure("Tidal", "optional YouTube matching", error)
        return PlaybackEntry(secrets.token_hex(12), reference, None, meta, requester_id)

    @playback_request()
    async def _handle_youtube_video(self, ctx: commands.Context, video_id: str) -> None:
        stop_generation = self._stop_generations[ctx.guild.id]
        session = await self._prepare_playback_session(ctx)
        if session is None:
            return
        try:
            video = await self._youtube_video_metadata(video_id)
            entry = await self._youtube_entry(video, ctx.author.id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _log_provider_failure("YouTube", "video metadata", error)
            await ctx.send(embed=_error_embed(Messages.ERROR_YOUTUBE_FAILED))
            return
        await self._admit_entry(ctx, session, entry, stop_generation=stop_generation)

    @playback_request()
    async def _handle_public_audio(self, ctx: commands.Context, parsed: ProviderURL) -> None:
        """Queue public SoundCloud/Bandcamp references without TIDAL authentication."""
        guild_id = ctx.guild.id
        stop_generation = self._stop_generations[guild_id]
        session = await self._prepare_playback_session(ctx)
        if session is None:
            return
        kind = SourceKind(parsed.provider.value)
        label = "SoundCloud" if kind is SourceKind.SOUNDCLOUD else "Bandcamp"
        cancel = None
        if parsed.content_type != "track":
            cancel = self._claim_batch(guild_id)
            if cancel is None:
                await ctx.send(embed=_error_embed(Messages.ERROR_BATCH_IN_PROGRESS))
                return
        message: discord.Message | None = None
        queued = skipped = total = 0
        status = "Cancelled"
        capacity_hit = False
        try:
            if parsed.content_type == "track":
                item = await self.public_audio_resolver.fetch_metadata(
                    SourceReference(kind, parsed.identifier, secret_token=parsed.secret_token),
                )
                entry = PlaybackEntry(secrets.token_hex(12), item.reference, None, item.meta, ctx.author.id)
                await self._admit_entry(ctx, session, entry, stop_generation=stop_generation)
                return

            message = await ctx.send(embed=discord.Embed(title=f"Importing {label} collection", color=COLOR_BLUE))
            items = await self.public_audio_resolver.fetch_collection(parsed.identifier, 100)
            total = len(items)
            if total == 0 and not cancel.is_set() and not self._closing:
                try:
                    await message.edit(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
                except Exception:
                    pass
                message = None
                return

            async def entries() -> AsyncIterator[PlaybackEntry]:
                for item in items:
                    yield PlaybackEntry(
                        secrets.token_hex(12), item.reference, None, item.meta, ctx.author.id,
                    )

            queued, skipped, capacity_hit, interrupted = await self._admit_collection_entries(
                ctx, session, entries(),
                guild_id=guild_id, stop_generation=stop_generation, cancel=cancel,
                message=message, title=f"Importing {label} collection",
                color=COLOR_BLUE, total=total,
            )
            status = self._import_status(interrupted, cancel, capacity=capacity_hit)
            if queued:
                await self._refresh_controller(guild_id, force=True)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            status = "Failed"
            _log_provider_failure(label, "public audio import", error)
            if isinstance(error, (PlaybackUnavailable, SourceResolutionError)):
                text = (
                    f"Could not read playable audio from this {label} link. "
                    "SoundCloud private tracks need a valid shared link; preview-only, "
                    "premium-only, or unavailable releases cannot be played."
                )
            else:
                text = Messages.ERROR_FETCH_FAILED
            await ctx.send(embed=_error_embed(text))
        finally:
            await self._edit_import_status(
                message, f"{label} collection", status,
                queued=queued, total=total, skipped=skipped, color=COLOR_BLUE,
                pending=max(0, total - queued - skipped), capacity=capacity_hit,
            )
            if cancel is not None:
                self._release_batch(guild_id, cancel)

    async def _lastfm_similar_tracks(
        self, artist: str, title: str, limit: int = 25,
    ) -> List[Tuple[str, str]]:
        """Get similar track names from Last.fm's public read-only API."""
        limit = max(0, min(limit, 25))
        if not limit:
            return []
        tokens = await self.bot.get_shared_api_tokens("lastfm")
        api_key = tokens.get("api_key")
        if not api_key or not artist or not title:
            return []

        params = {
            "method": "track.getsimilar", "artist": artist, "track": title,
            "limit": limit, "autocorrect": 1, "api_key": api_key, "format": "json",
        }
        try:
            if self._closing:
                return []
            session = self._lastfm_session
            if session is None or session.closed:
                session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=LASTFM_REQUEST_TIMEOUT)
                )
                self._lastfm_session = session
            async with session.get("https://ws.audioscrobbler.com/2.0/", params=params) as response:
                response.raise_for_status()
                payload = await response.json(content_type=None)
            similar = payload.get("similartracks") if isinstance(payload, dict) else None
            entries = similar.get("track", []) if isinstance(similar, dict) else []
            if isinstance(entries, dict):
                entries = [entries]
            if not isinstance(entries, list):
                return []
            pairs: List[Tuple[str, str]] = []
            # Enforce the requested workload even if the provider ignores its
            # limit. A malformed item must not discard its healthy neighbours.
            for item in islice(entries, limit):
                if not isinstance(item, dict) or not isinstance(item.get("artist"), dict):
                    continue
                artist_name, track_name = item["artist"].get("name"), item.get("name")
                if isinstance(artist_name, str) and isinstance(track_name, str):
                    artist_name, track_name = artist_name.strip(), track_name.strip()
                    if artist_name and track_name:
                        pairs.append((artist_name, track_name))
            return pairs
        except Exception as error:
            _log_provider_failure("Last.fm", "similar-track lookup", error)
            return []

    async def _delete_after(self, message: discord.Message, delay: float) -> None:
        """Delete a temporary message without leaving a task behind on cog unload."""
        try:
            await asyncio.sleep(delay)
            await _delete_message_safe(message)
        except asyncio.CancelledError:
            # Cancellation during unload must propagate like every other handler
            # here; the finally still unregisters the task either way.
            raise
        finally:
            task = asyncio.current_task()
            if task is not None:
                self._tasks.discard(task)

    async def _radio_candidates(self, guild_id: int, meta: TrackMeta) -> List[Any]:
        """Resolve Last.fm similar tracks without starving foreground Tidal work."""
        async with self._recommendation_lookup_slots:
            return await self._radio_candidates_limited(guild_id, meta)

    async def _radio_candidates_limited(self, guild_id: int, meta: TrackMeta) -> List[Any]:
        """Resolve one background recommendation workload to Tidal catalog tracks."""
        current_id = str(meta.get("track_id") or "")
        current_title = str(meta.get("title") or "").casefold().strip()
        current_artist = str(meta.get("artist") or "").casefold().strip()
        seen_ids = set(self._recent_track_ids[guild_id])
        seen_signatures = set(self._recent_track_signatures[guild_id])
        if current_id:
            seen_ids.add(current_id)
        if current_signature := self._meta_track_signature(meta):
            seen_signatures.add(current_signature)
        pairs = await self._lastfm_similar_tracks(
            str(meta.get("artist") or ""), str(meta.get("title") or ""), limit=25,
        )
        candidates: List[Any] = []
        used_ids: Set[str] = set()
        used_signatures: Set[str] = set()
        # Suggestions are background work. Keep spare Tidal API permits for an
        # interactive play/queue request instead of scheduling all 25 at once.
        for offset in range(0, len(pairs), RECOMMENDATION_SEARCH_CONCURRENCY):
            batch = pairs[offset:offset + RECOMMENDATION_SEARCH_CONCURRENCY]
            searches = await asyncio.gather(
                *(self.tidal.search(f"{artist} {title}", filter_remixes=False) for artist, title in batch),
                return_exceptions=True,
            )
            for (artist, title), results in zip(batch, searches):
                if isinstance(results, BaseException):
                    if not isinstance(results, Exception):
                        raise results
                    _log_provider_failure("Tidal", "suggestion lookup", results)
                    continue
                if not results:
                    continue
                track = select_best_tidal_track(NormalizedCandidate(title, (artist,), source="lastfm"), results)
                if track is None:
                    continue
                track_id = str(getattr(track, "id", "") or "")
                found_title = str(getattr(track, "name", "") or "").casefold().strip()
                found_artist = str(getattr(getattr(track, "artist", None), "name", "") or "").casefold().strip()
                signature = self._tidal_track_signature(track)
                if (
                    not track_id
                    or track_id in seen_ids
                    or track_id in used_ids
                    or (signature and (signature in seen_signatures or signature in used_signatures))
                ):
                    continue
                if found_title == current_title and found_artist == current_artist:
                    continue
                if self._is_playing_song_version(meta, track):
                    # The playing song in another version is not a suggestion.
                    continue
                used_ids.add(track_id)
                if signature:
                    used_signatures.add(signature)
                candidates.append(track)
                if len(candidates) >= 25:
                    break
            if len(candidates) >= 25:
                break
        if candidates:
            log.info("Last.fm produced %s Tidal suggestion(s) for guild %s.", len(candidates), guild_id)
            return candidates
        log.info("Last.fm returned no usable Tidal matches; using Tidal search fallback.")
        fallback_query = f"{meta.get('artist', '')} {meta.get('title', '')}".strip()
        fallback = await self.tidal.search(fallback_query, filter_remixes=False)
        fallback_candidates: List[Any] = []
        for track in fallback:
            track_id = str(getattr(track, "id", "") or "")
            signature = self._tidal_track_signature(track)
            if (
                not track_id
                or track_id in seen_ids
                or track_id in used_ids
                or (signature and (signature in seen_signatures or signature in used_signatures))
            ):
                continue
            if self._is_playing_song_version(meta, track):
                # The playing song in another version is not a suggestion.
                continue
            used_ids.add(track_id)
            if signature:
                used_signatures.add(signature)
            fallback_candidates.append(track)
            if len(fallback_candidates) >= 25:
                break
        return fallback_candidates

    @staticmethod
    def _recommendation_source(meta: TrackMeta | None) -> str:
        """Return the stable ID used to keep suggestions tied to one track."""
        values = meta or {}
        if values.get("source") == "Uploaded file":
            return ""
        track_id = str(values.get("track_id") or "")
        if track_id:
            return f"id:{track_id}"
        # Use the same identity normalization as matching so punctuation and
        # Unicode variants of one recording share a recommendation cache entry.
        title = normalize_identity_text(values.get("title"))
        artist = normalize_identity_text(values.get("artist"))
        return f"text:{artist}\x00{title}" if title or artist else ""

    def _cached_recommendations(self, guild_id: int, meta: TrackMeta | None) -> List[Any]:
        source = self._recommendation_source(meta)
        cached = self._recommendation_cache.get(guild_id)
        if not source or cached is None or cached[0] != source:
            return []
        return cached[1]

    def _recommendations_cached(self, guild_id: int, meta: TrackMeta | None) -> bool:
        source = self._recommendation_source(meta)
        cached = self._recommendation_cache.get(guild_id)
        return bool(source and cached is not None and cached[0] == source)

    async def _get_recommendations(self, guild_id: int, meta: TrackMeta) -> List[Any]:
        """Deduplicate recommendation lookups for the same playing track."""
        source = self._recommendation_source(meta)
        if not source:
            return []
        if self._recommendations_cached(guild_id, meta):
            return self._cached_recommendations(guild_id, meta)

        task = self._recommendation_tasks.get(guild_id)
        if task is None or task.done() or self._recommendation_task_sources.get(guild_id) != source:
            if task is not None and not task.done():
                task.cancel()
            task = asyncio.create_task(
                self._radio_candidates(guild_id, meta),
                name=f"tidalplayer-recommendations-{guild_id}-{source}",
            )

            def _consume_result(completed: asyncio.Task[list[Any]]) -> None:
                # A cancelled final waiter may leave this task to finish alone.
                if not completed.cancelled():
                    completed.exception()
                # The result is only useful while pinned for coalescing; with
                # every waiter gone the completed task must not linger.
                if self._recommendation_tasks.get(guild_id) is completed:
                    self._recommendation_tasks.pop(guild_id, None)
                    self._recommendation_task_sources.pop(guild_id, None)

            task.add_done_callback(_consume_result)
            self._recommendation_tasks[guild_id] = task
            self._recommendation_task_sources[guild_id] = source

        failed = False
        try:
            recommendations = await _await_detached(task)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            failed = True
            log.warning("Could not load recommendations for guild %s (%s)", guild_id, type(error).__name__)
            recommendations = []
        finally:
            if task.done() and self._recommendation_tasks.get(guild_id) is task:
                self._recommendation_tasks.pop(guild_id, None)
                self._recommendation_task_sources.pop(guild_id, None)

        if not failed and not self._closing:
            active_meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
            if self._recommendation_source(active_meta) == source:
                self._recommendation_cache[guild_id] = (source, recommendations)
        return recommendations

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

    async def _controller_progress_loop(self, guild_id: int, entry_id: str) -> None:
        """Refresh the live controller panel periodically while a track plays."""
        consecutive_failures = 0
        try:
            while not self._closing:
                base_interval = float(CONTROLLER_PROGRESS_INTERVAL)
                if base_interval <= 0:
                    break
                delay = (
                    base_interval
                    if consecutive_failures == 0
                    else min(60.0, base_interval * (2 ** consecutive_failures))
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

    def _schedule_controller_recommendations(self, guild_id: int) -> None:
        """Populate the controller suggestions after its first, immediate send."""
        meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
        source = self._recommendation_source(meta)
        if not source or self._recommendations_cached(guild_id, meta):
            return
        if not TIDALAPI_AVAILABLE or getattr(self.tidal, "_login_cache", None) is False:
            return

        expected_name = f"tidalplayer-controller-recommendations-{guild_id}-{source}"
        existing = self._controller_recommendation_tasks.get(guild_id)
        if existing is not None and not existing.done():
            if existing.get_name() == expected_name:
                return
            existing.cancel()
        task = asyncio.create_task(
            self._refresh_controller_recommendations(guild_id, source),
            name=expected_name,
        )
        self._controller_recommendation_tasks[guild_id] = task

    async def _refresh_controller_recommendations(self, guild_id: int, source: str) -> None:
        generation = self._stop_generations[guild_id]
        entry = self._current_entries.get(guild_id)
        try:
            meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
            if self._recommendation_source(meta) != source or meta is None:
                return
            if not await self._get_recommendations(guild_id, meta):
                return
            current = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
            if self._recommendation_source(current) != source:
                return
            message = self._controller_messages.get(guild_id)
            if message is None:
                return

            async def still_current() -> bool:
                current_meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
                return (
                    not self._closing
                    and generation == self._stop_generations[guild_id]
                    and self._current_entries.get(guild_id) is entry
                    and self._controller_messages.get(guild_id) is message
                    and self._recommendation_source(current_meta) == source
                )

            async with self._controller_lock(guild_id):
                if not await still_current():
                    return
                player = await self._get_session_for_guild(guild_id)
                view = await self._controller_view(
                    guild_id, paused=player.snapshot().paused if player else False,
                )
                await self._activate_controller_view_locked(
                    guild_id, view,
                    lambda active_view: message.edit(view=active_view, allowed_mentions=discord.AllowedMentions.none()),
                    still_current=still_current,
                )
        except asyncio.CancelledError:
            raise
        except (discord.HTTPException, discord.Forbidden, discord.NotFound):
            log.debug("Could not update controller recommendations for guild %s", guild_id)
        except Exception as error:
            log.warning("Could not update controller recommendations for guild %s (%s)", guild_id, type(error).__name__)
        finally:
            task = asyncio.current_task()
            if task is not None and self._controller_recommendation_tasks.get(guild_id) is task:
                self._controller_recommendation_tasks.pop(guild_id, None)

    async def _controller_view(
        self, guild_id: int, paused: bool = False,
    ) -> PlayerControllerView:
        meta = self._controller_meta.get(guild_id) or self._current_meta.get(guild_id)
        recommendations = self._cached_recommendations(guild_id, meta)
        autoplay_enabled = await self._get_autoplay_enabled(guild_id)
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

    async def _resend_controller_for_track_start(
        self, *, guild_id: int, ctx: commands.Context | None = None,
    ) -> bool:
        async with self._controller_lock(guild_id):
            return await self._resend_controller_for_track_start_locked(guild_id=guild_id, ctx=ctx)

    async def _resend_controller_for_track_start_locked(
        self, *, guild_id: int, ctx: commands.Context | None = None,
    ) -> bool:
        entry = self._current_entries.get(guild_id)
        if entry is None or not await self._entry_is_current(guild_id, entry.entry_id):
            return False
        previous = self._controller_messages.get(guild_id)
        channel = self._playback_channels.get(guild_id)
        if channel is None or not await self._entry_is_current(guild_id, entry.entry_id):
            return False
        session = await self.backend.get(guild_id)
        if session is None:
            return False
        view = await self._controller_view(guild_id, session.snapshot().paused)
        published = False
        try:
            if not await self._entry_is_current(guild_id, entry.entry_id):
                return False
            sender = ctx if ctx is not None else channel
            message = await sender.send(view=view, allowed_mentions=discord.AllowedMentions.none())
            if not await self._entry_is_current(guild_id, entry.entry_id):
                await _delete_message_safe(message)
                return False
            # The new panel is live: only now retire the previous one, so a
            # failed send leaves the guild with its working controller.
            self._stop_controller_view(guild_id)
            if previous is not None:
                await _delete_message_safe(previous)
            if not await self._entry_is_current(guild_id, entry.entry_id):
                await _delete_message_safe(message)
                return False
            self._controller_views[guild_id] = view
            self._controller_messages[guild_id] = message
            published = True
            return True
        except discord.HTTPException:
            return False
        finally:
            # This view has no timeout. Cancelled sends/ownership checks must
            # release it just like rejected or stale Discord responses do.
            if not published:
                view.stop()

    def _remember_track(self, guild_id: int, meta: TrackMeta) -> None:
        track_id = str(meta.get("track_id") or "")
        recent_ids = self._recent_track_ids[guild_id]
        if track_id and (not recent_ids or recent_ids[-1] != track_id):
            recent_ids.append(track_id)
        signature = self._meta_track_signature(meta)
        recent_signatures = self._recent_track_signatures[guild_id]
        if signature and (not recent_signatures or recent_signatures[-1] != signature):
            recent_signatures.append(signature)

    async def controller_skip(self, interaction: discord.Interaction) -> None:
        """Skip the track the panel showed, never the one that replaced it."""
        if interaction.guild is None:
            return
        guild_id = interaction.guild.id
        # Track starts and enqueues bump this counter; a click dispatched before
        # a boundary must not skip a track the user never saw.
        generation = self._guild_generations[guild_id]
        if not await safe_defer(interaction):
            return
        if self._closing or generation != self._guild_generations[guild_id]:
            return
        session = await self.backend.get(guild_id)
        if session is None:
            await safe_followup(interaction, "Nothing is playing.", ephemeral=True)
            return
        current = session.snapshot().current
        if self._closing or generation != self._guild_generations[guild_id]:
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

    async def _get_autoplay_enabled(self, guild_id: int) -> bool:
        cached = self._autoplay_cache.get(guild_id)
        if cached is not None:
            return cached
        enabled = bool(await self.config.guild_from_id(guild_id).autoplay_enabled())
        self._autoplay_cache[guild_id] = enabled
        return enabled

    async def _set_autoplay(self, guild: discord.Guild, mode: bool | None) -> bool:
        async with self._guild_lock(guild.id):
            setting = self.config.guild(guild).autoplay_enabled
            if mode is None:
                enabled = bool(await setting())
            else:
                enabled = bool(mode)
                await setting.set(enabled)
                if not enabled:
                    task = self._autoplay_tasks.pop(guild.id, None)
                    if task is not None:
                        task.cancel()
            self._autoplay_cache[guild.id] = enabled
            return enabled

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
        self, guild_id: int, interaction: discord.Interaction | None = None,
        *, force: bool = False,
    ) -> bool:
        async with self._controller_lock(guild_id):
            return await self._refresh_controller_locked(guild_id, interaction, force=force)

    async def _refresh_controller_locked(
        self, guild_id: int, interaction: discord.Interaction | None = None,
        *, force: bool = False,
    ) -> bool:
        if self._closing:
            return False
        if interaction is None and guild_id not in self._controller_messages:
            return False
        now = asyncio.get_running_loop().time()
        if interaction is None and not force:
            last = self._controller_last_refresh.get(guild_id, 0.0)
            if now - last < CONTROLLER_REFRESH_COOLDOWN:
                return False
            # The timestamp is written after a successful edit below: a failed
            # edit keeps the fast retry available.
        generation = self._stop_generations[guild_id]
        player = await self._get_session_for_guild(guild_id)
        snapshot = player.snapshot() if player else None
        entry = snapshot.current if snapshot else None
        entry_id = entry.entry_id if entry else None
        message = self._controller_messages.get(guild_id)
        if (interaction is not None and interaction.message is not None and message is not None
                and interaction.message is not message
                and getattr(interaction.message, "id", None) != getattr(message, "id", None)):
            return False

        async def still_current() -> bool:
            if (self._closing or generation != self._stop_generations[guild_id]
                    or self._controller_messages.get(guild_id) is not message):
                return False
            current_player = await self._get_session_for_guild(guild_id)
            if current_player is not player:
                return False
            current = current_player.snapshot().current if current_player else None
            return (current.entry_id if current else None) == entry_id

        paused = snapshot.paused if snapshot else False
        view = await self._controller_view(guild_id, paused)
        if interaction is not None:
            try:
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
                # The interaction token or panel is unusable here; the previous
                # view stays registered and the next background refresh retries.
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
                await self._activate_controller_view_locked(
                    guild_id, view, lambda active_view: message.edit(view=active_view, allowed_mentions=discord.AllowedMentions.none()),
                    still_current=still_current,
                )
            except (discord.NotFound, discord.Forbidden):
                # The panel was deleted or lost access: stop mapping to it so
                # every later refresh does not retry a message that is gone.
                if self._controller_messages.get(guild_id) is message:
                    self._controller_messages.pop(guild_id, None)
                    self._stop_controller_view(guild_id)
                return False
            except discord.HTTPException:
                # Transient edit failure (429/5xx): keep the mapping and retry
                # on a later refresh instead of abandoning a live panel.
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
        # Read-modify-write under the guild lock: two rapid clicks must net to
        # one toggle instead of both setting the same state.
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
        if new_paused:
            self._cancel_controller_progress(interaction.guild.id)
        else:
            self._schedule_controller_progress(interaction.guild.id)

    async def controller_stop(self, interaction: discord.Interaction) -> None:
        """Stop the player and clear its queue, regardless of the current track."""
        if interaction.guild is None:
            return
        guild_id = interaction.guild.id
        if not await safe_defer(interaction):
            return
        claim = self._stop_generations[guild_id]
        await self._stop_playback(guild_id)
        if self._stop_generations[guild_id] != claim + 1:
            # A concurrent stop advanced the generation again while this one
            # was winding down: one notice per intent is enough.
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
        stop_generation = self._stop_generations[guild_id]
        generation = self._guild_generations[guild_id]
        selected_id = str(getattr(tidal_track, "id", "") or "")
        if not selected_id:
            return "failed"
        signature = self._tidal_track_signature(tidal_track)
        try:
            if self._closing or stop_generation != self._stop_generations[guild_id]:
                return "failed"
            if generation != self._guild_generations[guild_id]:
                return "failed"
            if await self._is_current_or_queued_track(guild_id, selected_id, signature):
                return "duplicate"
            meta = await self._extract_meta(tidal_track)
            # Serialize the check/enqueue window: two clicks on the same option
            # must not both observe an empty queue and enqueue the track twice.
            async with self._guild_lock(guild_id):
                if self._closing or stop_generation != self._stop_generations[guild_id]:
                    return "failed"
                # A track-start reseal moves the panel generation: a click from
                # the superseded suggestion list is stale by then.
                if generation != self._guild_generations[guild_id]:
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
            message = await safe_followup(interaction, embed=make_queue_embed(meta), wait=True)
            if message is not None and not self._closing:
                task = asyncio.create_task(self._delete_after(message, QUEUED_EMBED_DELETE_DELAY))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            return "queued"
        except asyncio.CancelledError:
            raise
        except (PlaybackUnavailable, ValueError):
            return "failed"
        except discord.HTTPException:
            return "queued"
        except Exception as error:
            # An unexpected provider or entry failure must not escape as a
            # silent dead click: report the fixed category, let the caller's
            # "could not queue" notice answer the user.
            _log_provider_failure("Tidal", "suggestion queue", error)
            return "failed"

    async def _autoplay_allowed(self, guild_id: int, session: PlaybackSession, generation: int) -> bool:
        if self._closing or generation != self._guild_generations[guild_id]:
            return False
        if not await self._get_autoplay_enabled(guild_id):
            return False
        if await self.backend.get(guild_id) is not session:
            return False
        snapshot = session.snapshot()
        return not snapshot.current and not snapshot.queued and generation == self._guild_generations[guild_id]

    async def _run_autoplay(self, guild_id: int, previous: PlaybackEntry, generation: int) -> None:
        try:
            session = await self.backend.get(guild_id)
            if session is None or not await self._autoplay_allowed(guild_id, session, generation):
                return
            if not TIDALAPI_AVAILABLE or not await self.tidal.is_logged_in():
                return
            candidates = await self._get_recommendations(guild_id, previous.meta)
            for track in candidates:
                if not await self._autoplay_allowed(guild_id, session, generation):
                    return
                if self._is_recent_autoplay_track(guild_id, track):
                    continue
                try:
                    meta = await self._extract_meta(track)
                    entry = self._tidal_entry(track, meta, None)
                except (AttributeError, KeyError, TypeError, ValueError):
                    continue
                if await session.enqueue(entry):
                    return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _log_provider_failure("Tidal", "autoplay", error)
        finally:
            if self._autoplay_tasks.get(guild_id) is asyncio.current_task():
                self._autoplay_tasks.pop(guild_id, None)

    def _schedule_autoplay(self, guild_id: int, previous: PlaybackEntry, generation: int) -> None:
        if previous.primary.kind is SourceKind.ATTACHMENT:
            return
        # Cancel-and-replace: a slow, already-superseded lookup must not stop
        # the scheduler from registering a task for the fresh queue end — the
        # cancelled task aborts on its own generation check.
        candidate = self._autoplay_tasks.get(guild_id)
        if candidate is not None and not candidate.done():
            candidate.cancel()
        self._autoplay_tasks[guild_id] = asyncio.create_task(
            self._run_autoplay(guild_id, previous, generation),
            name=f"tidalplayerexp-autoplay-{guild_id}",
        )

    async def _interactive_select(self, ctx: commands.Context, tracks: List[Any]) -> Optional[Any]:
        if not tracks:
            return None
        top = tracks[:5]
        desc = []
        for i, t in enumerate(top):
            name = getattr(t, "full_name", None) or getattr(t, "name", "Unknown")
            artist_obj = getattr(t, "artist", None)
            artist = getattr(artist_obj, "name", "Unknown") if artist_obj else "Unknown"
            album_obj = getattr(t, "album", None)
            album = getattr(album_obj, "name", None) if album_obj else None
            raw_duration = getattr(t, "duration", 0)
            dur = (
                format_duration(raw_duration)
                if isinstance(raw_duration, int)
                and not isinstance(raw_duration, bool)
                and raw_duration > 0
                else "Unknown"
            )
            line = f"**{i + 1}.** {escape_display(name, 200)} \u2014 {escape_display(artist, 160)}"
            if album:
                line += f" *({escape_display(album, 160)})*"
            line += f" `[{dur}]`"
            desc.append(line)
        embed = discord.Embed(title="Select a Track", description="\n".join(desc), color=COLOR_BLUE)
        view = TrackSelectView(top, ctx.author, timeout=float(INTERACTIVE_TIMEOUT))
        msg = None
        try:
            msg = await ctx.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
            selected = await view.wait_for_selection()
        finally:
            view.stop()
            if msg is not None:
                await _delete_message_safe(msg)
        if view._timed_out:
            await ctx.send(embed=_error_embed(Messages.ERROR_TIMEOUT))
        return selected

    @staticmethod
    def _import_status(interrupted: bool, cancel: asyncio.Event, *, capacity: bool = False) -> str:
        """One status rule for every collection import: nothing else counts as finished."""
        if capacity:
            # A full queue is neither a user cancellation nor a provider fault.
            return "Stopped"
        return "Cancelled" if interrupted or cancel.is_set() else "Finished"

    @staticmethod
    async def _edit_import_status(
        message: discord.Message | None,
        label: str,
        status: str,
        *,
        queued: int,
        total: int,
        skipped: int,
        color: int,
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
            # An interrupted import never tried everything; name the difference
            # instead of counting untouched items as failures.
            description = f"{description} {pending} not attempted."
        if capacity:
            description = f"{description} The queue was full; clear it and retry."
        if partial and status == "Finished":
            # The counted total is only what the provider listed; say so rather
            # than presenting a truncated listing as the whole playlist.
            description = f"{description} The playlist listing was partial; later tracks may be missing."
        embed = discord.Embed(title=title, description=description, color=color)
        try:
            await message.edit(embed=embed)
        except Exception:
            return

    async def _edit_progress_message(self, msg: discord.Message, embed: discord.Embed) -> None:
        # Rate-limit per message, never per guild: two concurrent imports share a
        # guild, and a DM has no guild at all. Keying on the guild would let one
        # message suppress every other one, while keying on a DM's message id
        # would disable the limit entirely.
        now = asyncio.get_running_loop().time()
        last_edit = self._last_progress_edit.get(msg.id)
        if last_edit is not None and now - last_edit < PROGRESS_EDIT_RATELIMIT:
            return
        try:
            await msg.edit(embed=embed)
        except Exception:
            return
        # A message only needs to be remembered until its window expires, so the
        # map stays bounded by concurrent imports instead of growing forever.
        self._prune_progress_edits(now)
        self._last_progress_edit[msg.id] = now

    def _prune_progress_edits(self, now: float) -> None:
        """Forget edit timestamps whose rate-limit window has already passed."""
        stale = [
            message_id
            for message_id, edited_at in self._last_progress_edit.items()
            if now - edited_at >= PROGRESS_EDIT_RATELIMIT
        ]
        for message_id in stale:
            self._last_progress_edit.pop(message_id, None)

    async def _fetch_all_spotify_tracks(self, playlist_id: str) -> List[Any]:
        cancel = _ACTIVE_BATCH_CANCEL.get()
        all_items: List[Any] = []
        seen_next: set[str] = set()
        offset = 0
        while offset < MAX_ITEMS:
            if self._closing or (cancel is not None and cancel.is_set()):
                break
            resp = await self._run_spotify(
                lambda client, o=offset: client.playlist_items(
                    playlist_id, limit=100, offset=o,
                    fields="items(item(name,artists(name),external_ids,duration_ms)),next",
                ),
                timeout=20.0,
            )
            if not isinstance(resp, dict):
                break
            page = resp.get("items")
            if not isinstance(page, list) or not page:
                # An empty page cannot advance the offset; bail out instead of
                # re-requesting the same window forever.
                break
            all_items.extend(
                item
                for item in page
                if isinstance(item, dict) and (item.get("item") or item.get("track"))
            )
            next_url = resp.get("next")
            if (
                not isinstance(next_url, str)
                or not next_url
                or next_url in seen_next
            ):
                break
            seen_next.add(next_url)
            offset += len(page)
        return all_items[:MAX_ITEMS]

    async def _fetch_all_spotify_album_tracks(self, album_id: str, album_meta: dict | None = None) -> Tuple[List[Any], str]:
        cancel = _ACTIVE_BATCH_CANCEL.get()
        all_items: List[Any] = []
        album_name = album_id
        try:
            alb = album_meta if album_meta is not None else await self._run_spotify(
                lambda client: client.album(album_id),
                timeout=15.0,
            )
            if not isinstance(alb, dict):
                return [], album_name
            album_name = alb.get("name", album_id)
            tracks = alb.get("tracks", {})
            if not isinstance(tracks, dict):
                return [], album_name
            page = tracks.get("items")
            if not isinstance(page, list):
                return [], album_name
            all_items.extend(item for item in page if isinstance(item, dict))
            # `tracks` is the album's embedded paging object. Follow it with
            # spotipy's public pagination helper rather than its private `_get`,
            # which may not survive a spotipy upgrade.
            resp = tracks
            next_url = resp.get("next")
            seen_next_urls: set[str] = set()
            while (
                isinstance(next_url, str)
                and next_url
                and next_url not in seen_next_urls
                and len(all_items) < MAX_ITEMS
            ):
                if self._closing or (cancel is not None and cancel.is_set()):
                    break
                seen_next_urls.add(next_url)
                resp = await self._run_spotify(
                    lambda client, r=resp: client.next(r),
                    timeout=20.0,
                )
                if not isinstance(resp, dict):
                    break
                page = resp.get("items")
                if not isinstance(page, list):
                    break
                all_items.extend(item for item in page if isinstance(item, dict))
                next_url = resp.get("next")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Re-raise so the caller reports a failed import instead of
            # presenting a silently truncated album as complete.
            _log_provider_failure("Spotify", "album fetch", error)
            raise
        if len(all_items) > MAX_ITEMS:
            log.warning("Spotify album %s exceeds %s tracks; truncating import.", album_id, MAX_ITEMS)
        return all_items[:MAX_ITEMS], album_name

    async def _fetch_all_youtube_tracks(self, playlist_id: str) -> Tuple[List[Any], bool]:
        """Return the playlist items and whether the listing stopped early."""
        cancel = _ACTIVE_BATCH_CANCEL.get()
        all_items: List[Any] = []
        page_token: Optional[str] = None
        seen_page_tokens: set[str] = set()
        raw_count = 0
        truncated = False
        while raw_count < MAX_ITEMS:
            if self._closing or (cancel is not None and cancel.is_set()):
                truncated = True
                break
            if page_token:
                if page_token in seen_page_tokens:
                    log.warning(
                        "YouTube repeated a playlist page token for playlist %s; stopping import.",
                        playlist_id,
                    )
                    truncated = True
                    break
                seen_page_tokens.add(page_token)
            kwargs: Dict[str, Any] = {"part": "snippet", "playlistId": playlist_id, "maxResults": 50}
            if page_token:
                kwargs["pageToken"] = page_token
            resp = await self._run_ext_blocking(
                self.yt.playlistItems().list(**kwargs).execute, timeout=20.0
            )
            if not isinstance(resp, dict):
                log.warning("YouTube returned a malformed playlist response for playlist %s.", playlist_id)
                truncated = True
                break
            items = resp.get("items", [])
            if not isinstance(items, list):
                log.warning("YouTube returned malformed playlist items for playlist %s.", playlist_id)
                truncated = True
                break
            remaining = MAX_ITEMS - raw_count
            raw_count += max(1, len(items))
            for item in items[:remaining]:
                if not isinstance(item, dict):
                    continue
                snippet = item.get("snippet")
                if not isinstance(snippet, dict):
                    continue
                title = str(snippet.get("title") or "").casefold()
                if title not in YOUTUBE_SKIP_TITLES:
                    all_items.append(item)
            next_page_token = resp.get("nextPageToken")
            if not isinstance(next_page_token, str) or not next_page_token:
                break
            if raw_count >= MAX_ITEMS:
                # More pages exist but the item cap was reached.
                truncated = True
                break
            page_token = next_page_token
        return all_items[:MAX_ITEMS], truncated

    async def _resolve_and_extract(
        self,
        item: Any,
        item_processor: Callable[[Any], Any],
        filter_remixes: bool,
        provider: str = "Tidal",
    ) -> Optional[Tuple[Any, TrackMeta]]:
        try:
            query = item_processor(item)
            if not query:
                return None
            if isinstance(query, NormalizedCandidate) and not query.isrc and not query.query.strip():
                return None
            track = None
            if _is_tidal_track(query):
                track = query
            else:
                if isinstance(query, NormalizedCandidate) and query.isrc:
                    track = await self.tidal.get_track_by_isrc(query.isrc)
                if isinstance(query, str) and (isrc_match := ISRC_PATTERN.match(query)):
                    track = await self.tidal.get_track_by_isrc(isrc_match.group(1).upper())
                if not track:
                    results = await self.tidal.search(query.query if isinstance(query, NormalizedCandidate) else query, filter_remixes=filter_remixes)
                    if results:
                        track = select_best_tidal_track(query, results)
            if not track:
                return None
            meta = await self._extract_meta(track)
            return track, meta
        except Exception as error:
            _log_provider_failure(provider, "batch track resolution", error)
            return None

    # NOTE: deliberately not decorated with @playback_request(batch=True):
    # every caller (_handle_album, _handle_playlist, ...) is already a
    # batch=True handler, so decorating this would make the inner claim fail
    # against the outer one. The decorator on the caller is the sole claimant
    # and its event is reused via request.batch below.
    async def _process_track_list(
        self,
        ctx: commands.Context,
        items: List[Any],
        name: str,
        item_processor: Callable[[Any], Any],
        color: discord.Color = discord.Color.blue(),
        thumbnail_url: Optional[str] = None,
        provider: str = "Tidal",
    ) -> None:
        if not items:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
            return
        if not await self.check_ready(ctx):
            return
        filter_remixes = await self.config.guild(ctx.guild).filter_remixes()
        player = await self._prepare_playback_session(ctx)
        if not player:
            return
        guild_id = ctx.guild.id
        request = current_request(self, ctx)
        # The outer batch=True handler (or this method, when called without one)
        # is the sole claimant; reuse an attached event and only release an
        # event this method claimed itself.
        cancel_event = request.batch if request is not None else None
        owns_batch = False
        if cancel_event is None:
            cancel_event = self._claim_batch(guild_id)
            owns_batch = cancel_event is not None
        if cancel_event is None:
            await ctx.send(embed=_error_embed(Messages.ERROR_BATCH_IN_PROGRESS))
            return
        # Provider-controlled collection names are untrusted: escape before
        # clamping so titles and the Source line cannot inject Markdown.
        thumbnail_url = safe_display_url(thumbnail_url, 2048)
        source_name = escape_display(name, 100)
        trunc_name = clamp_text(source_name, 50)
        total = len(items)
        initial_embed = discord.Embed(
            title=Messages.PROGRESS_QUEUEING.format(name=trunc_name, count=total), color=color
        )
        if thumbnail_url:
            initial_embed.set_thumbnail(url=thumbnail_url)
        try:
            pmsg = await ctx.send(embed=initial_embed)
        except BaseException:
            if owns_batch:
                self._release_batch(guild_id, cancel_event)
            raise
        queued, skipped, last_up = 0, 0, 0
        interrupted = False
        capacity_hit = False
        try:
            for chunk_start in range(0, total, SEARCH_BATCH_SIZE):
                if cancel_event.is_set():
                    interrupted = True
                    break
                if await self.backend.get(guild_id) is not player or self._closing:
                    interrupted = True
                    break
                chunk_items = items[chunk_start:chunk_start + SEARCH_BATCH_SIZE]
                tasks = [
                    self._resolve_and_extract(item, item_processor, filter_remixes, provider)
                    for item in chunk_items
                ]
                resolved_chunk = await asyncio.gather(*tasks)
                chunk_queued, chunk_skipped, chunk_reason = await self._queue_resolved_chunk(
                    ctx, player, list(resolved_chunk), cancel_event
                )
                queued += chunk_queued
                skipped += chunk_skipped
                if chunk_reason is not None:
                    capacity_hit = chunk_reason == "capacity"
                    interrupted = True
                    break
                current_count = min(chunk_start + len(chunk_items), total)
                if current_count - last_up >= BATCH_UPDATE_INTERVAL or current_count == total:
                    upd = discord.Embed(
                        title=Messages.PROGRESS_QUEUEING.format(name=trunc_name, count=total),
                        description=Messages.SUCCESS_PARTIAL_QUEUE.format(
                            queued=queued, total=total, skipped=skipped
                        ),
                        color=color,
                    )
                    if thumbnail_url:
                        upd.set_thumbnail(url=thumbnail_url)
                    await self._edit_progress_message(pmsg, upd)
                    last_up = current_count
            if queued:
                await self._refresh_controller(guild_id, force=True)
        except Exception as error:
            interrupted = True
            _log_provider_failure(provider, "batch queue processing", error)
            try:
                await pmsg.edit(embed=_error_embed(Messages.ERROR_FETCH_FAILED))
            except Exception:
                pass
        else:
            status = self._import_status(interrupted, cancel_event, capacity=capacity_hit)
            if status == "Finished":
                final = discord.Embed(
                    title=Messages.SUCCESS_PARTIAL_QUEUE.format(queued=queued, total=total, skipped=skipped),
                    description=f"Source: {source_name}",
                    color=color,
                )
            else:
                description = f"Queued {queued}/{total}. Skipped {skipped}."
                pending = max(0, total - queued - skipped)
                if pending:
                    description += f" {pending} not attempted."
                if capacity_hit:
                    description += " The queue was full; clear it and retry."
                final = discord.Embed(
                    title=f"{status} importing {trunc_name}",
                    description=description,
                    color=color,
                )
            if thumbnail_url:
                final.set_thumbnail(url=thumbnail_url)
            try:
                await pmsg.edit(embed=final)
            except Exception:
                pass
        finally:
            if owns_batch:
                self._release_batch(guild_id, cancel_event)

    @playback_request()
    async def _handle_track(self, ctx: commands.Context, tid: str) -> None:
        t = await self.tidal.get_track(tid)
        if t:
            await self._load_and_queue_track(ctx, t)
        else:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))

    @playback_request()
    async def _handle_video(self, ctx: commands.Context, vid: str) -> None:
        v = await self.tidal.get_video(vid)
        if v:
            await self._load_and_queue_track(ctx, v, kind=SourceKind.TIDAL_VIDEO)
        else:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))

    @playback_request(batch=True)
    async def _handle_album(self, ctx: commands.Context, aid: str) -> None:
        alb = await self.tidal.get_album(aid)
        if not alb:
            await ctx.send(embed=_error_embed(Messages.ERROR_CONTENT_UNAVAILABLE))
            return
        async def _get_thumb() -> Optional[str]:
            try:
                if hasattr(alb, "image"):
                    return alb.image(dimensions=320)
            except Exception:
                pass
            return None
        tracks = await self.tidal.get_items(alb)
        thumb = await _get_thumb()
        await self._process_track_list(ctx, tracks, getattr(alb, "name", aid), lambda t: t, thumbnail_url=thumb)

    @playback_request(batch=True)
    async def _handle_playlist(self, ctx: commands.Context, pid: str) -> None:
        pl = await self.tidal.get_playlist(pid)
        if not pl:
            await ctx.send(embed=_error_embed(Messages.ERROR_CONTENT_UNAVAILABLE))
            return
        tracks = await self.tidal.get_items(pl)
        await self._process_track_list(ctx, tracks, getattr(pl, "name", pid), lambda t: t)

    @playback_request(batch=True)
    async def _handle_mix(self, ctx: commands.Context, mid: str) -> None:
        mix = await self.tidal.get_mix(mid)
        if not mix:
            await ctx.send(embed=_error_embed(Messages.ERROR_CONTENT_UNAVAILABLE))
            return
        items = await self.tidal.get_items(mix)
        name = getattr(mix, "title", None) or getattr(mix, "name", None) or "Tidal Mix"
        await self._process_track_list(ctx, items, name, lambda t: t, COLOR_PURPLE)


    async def _play_request(self, ctx: commands.Context, *, query: str, platform: Literal["tidal", "youtube", "soundcloud"] | None = None) -> None:
        """Handle regular provider links, ISRCs, and search queries."""
        await self._defer(ctx)
        # Normalize once: every downstream matcher (URL, ISRC, search) should
        # see the same text, or a stray trailing space defeats anchored ISRC
        # detection while the empty check still passes.
        query = query.strip() if isinstance(query, str) else ""
        if not query:
            await self._reply(ctx, "Use `play <link/search>` or `playfile` for uploaded audio. See `musichelp`.")
            return
        if self._closing or not self._initialized:
            await ctx.send(embed=_error_embed(Messages.ERROR_STILL_LOADING))
            return
        try:
            # ``isrc:`` is search syntax, not a URL scheme; validating it as a
            # provider URL would reject every ISRC before the ISRC branch runs.
            provider_url = None if ISRC_PATTERN.match(query) else parse_provider_url(query)
        except MalformedProviderURL:
            await ctx.send(embed=_error_embed(Messages.ERROR_INVALID_URL.format(platform="provider", content_type="link")))
            return
        if platform not in {None, "tidal", "youtube", "soundcloud"}:
            await self._reply(ctx, "Choose TIDAL, YouTube, or SoundCloud as the search platform.")
            return
        request = current_request(self, ctx)
        if request is not None and request.next_up and provider_url is not None and provider_url.content_type not in {"track", "video"}:
            await self._reply(ctx, "Playnext accepts one track, video, or search. Use play for albums and playlists.")
            return
        external_search = provider_url is None and platform in {"youtube", "soundcloud"}
        if provider_url is None and (
            len(query) > 300
            or any(ord(char) < 32 or unicodedata.category(char) == "Cc" for char in query)
        ):
            await self._reply(ctx, "Search terms must be at most 300 characters and contain no control characters.")
            return
        if (provider_url is None and not external_search) or (provider_url is not None and provider_url.provider in {ProviderKind.TIDAL, ProviderKind.SPOTIFY}):
            if not await self.check_ready(ctx):
                return
        session = await self._prepare_playback_session(ctx)
        if session is None:
            return
        if provider_url is None and platform in ("youtube", "soundcloud"):
            try:
                result = await search_provider(self.youtube_resolver, query, platform)
            except (PlaybackUnavailable, SourceResolutionError):
                await self._reply(ctx, "Could not search that platform right now. Try again or use a direct link.")
                return
            if result is None:
                await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
                return
            reference, metadata = result
            entry = PlaybackEntry(secrets.token_hex(12), reference, None, metadata, ctx.author.id)
            await self._admit_entry(ctx, session, entry)
            return
        if provider_url is not None:
            if provider_url.provider is ProviderKind.TIDAL:
                handlers = {
                    "track": self._handle_track,
                    "video": self._handle_video,
                    "album": self._handle_album,
                    "playlist": self._handle_playlist,
                    "mix": self._handle_mix,
                }
                await handlers[provider_url.content_type](ctx, provider_url.identifier)
            elif provider_url.provider is ProviderKind.SPOTIFY:
                handlers = {
                    "playlist": self._handle_spotify_playlist,
                    "album": self._handle_spotify_album,
                    "track": self._handle_spotify_track,
                }
                await handlers[provider_url.content_type](ctx, provider_url.identifier)
            elif provider_url.provider in {ProviderKind.SOUNDCLOUD, ProviderKind.BANDCAMP}:
                await self._handle_public_audio(ctx, provider_url)
            elif provider_url.content_type == "playlist":
                await self._handle_youtube_playlist(ctx, provider_url.identifier)
            else:
                await self._handle_youtube_video(ctx, provider_url.identifier)
            return
        if (isrc_match := ISRC_PATTERN.match(query)):
            isrc = isrc_match.group(1).upper()
            track = await self.tidal.get_track_by_isrc(isrc)
            if track:
                await self._load_and_queue_track(ctx, track)
            else:
                await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
            return
        filter_remixes = await self.config.guild(ctx.guild).filter_remixes()
        interactive = await self.config.guild(ctx.guild).interactive_search()
        results = await self.tidal.search(query, filter_remixes=filter_remixes)
        if not results:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
            return
        if interactive:
            selected = await self._interactive_select(ctx, results)
            if selected:
                await self._load_and_queue_track(ctx, selected)
        else:
            await self._load_and_queue_track(ctx, results[0])

    @commands.hybrid_command(name="play")
    @commands.guild_only()
    @playback_request()
    @commands.dynamic_cooldown(playback_cooldown, commands.BucketType.user)
    async def tplay(self, ctx: commands.Context, *, query: str) -> None:
        """Play a provider link or search query (TIDAL, YouTube, SoundCloud, Bandcamp, Spotify)."""
        await self._play_request(ctx, query=query)


    @commands.hybrid_command(name="yplay")
    @commands.guild_only()
    @playback_request()
    @commands.dynamic_cooldown(playback_cooldown, commands.BucketType.user)
    async def yplay(self, ctx: commands.Context, *, query: str) -> None:
        """Play a YouTube search result or YouTube video, never a TIDAL match."""
        query = query.strip()
        if not query:
            await self._reply(ctx, "Give me a YouTube search or video link.")
            return

        try:
            provider_url = parse_provider_url(query)
        except MalformedProviderURL:
            await self._reply(ctx, "That isn't a supported YouTube video link.")
            return

        if provider_url is None:
            # Do not let an unrecognized URL become a YouTube search.
            if "://" in query or query.lower().startswith(
                ("www.", "youtu.be/", "youtube.com/", "music.youtube.com/")
            ):
                await self._reply(ctx, "Use a supported YouTube video link or a search.")
                return

            # The cog's explicit platform search queues the YouTube result.
            await self._play_request(ctx, query=query, platform="youtube")
            return

        if (
            provider_url.provider is not ProviderKind.YOUTUBE
            or provider_url.content_type != "video"
        ):
            await self._reply(
                ctx,
                "yplay accepts YouTube videos only; playlists and other sites "
                "are not supported by this command.",
            )
            return

        await self._defer(ctx)

        if self._closing or not self._initialized:
            await self._reply(ctx, "The player is still loading.")
            return

        session = await self._prepare_playback_session(ctx)
        if session is None:
            return

        try:
            # yplay is the explicit YouTube override: build the entry directly
            # from YouTube metadata instead of TIDAL-upgrading it like /play.
            video = await self._youtube_video_metadata(provider_url.identifier)
            entry = PlaybackEntry(
                secrets.token_hex(12),
                SourceReference(SourceKind.YOUTUBE, provider_url.identifier),
                None,
                self._youtube_track_meta(video),
                ctx.author.id,
            )
        except Exception as error:
            _log_provider_failure("YouTube", "video metadata", error)
            await self._reply(ctx, "Could not load that YouTube video.")
            return

        await self._admit_entry(ctx, session, entry)
       
    @commands.hybrid_command(name="playfrom")
    @commands.guild_only()
    @playback_request()
    @commands.dynamic_cooldown(playback_cooldown, commands.BucketType.user)
    async def playfrom(
        self,
        ctx: commands.Context,
        platform: Literal["tidal", "youtube", "soundcloud"],
        *,
        query: str,
    ) -> None:
        """Search a chosen music platform. Supplied links keep their original provider routing."""
        await self._play_request(ctx, query=query, platform=platform)

    @commands.hybrid_command(name="playfile")
    @commands.guild_only()
    @playback_request()
    @commands.dynamic_cooldown(playback_cooldown, commands.BucketType.user)
    async def playfile(self, ctx: commands.Context, file: discord.Attachment | None = None) -> None:
        """Play audio from an uploaded audio/video file (up to 50 MiB), including MP4."""
        await self._defer(ctx)
        attachments = getattr(getattr(ctx, "message", None), "attachments", ()) or ()
        if file is None and not getattr(ctx, "interaction", None) and attachments:
            if len(attachments) != 1:
                await self._reply(ctx, "Attach exactly one audio/video file per playfile request.")
                return
            file = attachments[0]

        if file is None:
            await self._reply(ctx, "Attach an audio/video file to your command or pass `/playfile file:<attachment>`.")
            return

        if self._closing or not self._initialized:
            await ctx.send(embed=_error_embed(Messages.ERROR_STILL_LOADING))
            return

        try:
            reference, metadata = self.attachment_resolver.register(file)
        except ValueError as error:
            await self._reply(ctx, str(error))
            return

        session = None
        admitted = False
        try:
            session = await self._prepare_playback_session(ctx)
            if session is not None:
                entry = PlaybackEntry(secrets.token_hex(12), reference, None, metadata, ctx.author.id)
                admitted = (await self._admit_entry(ctx, session, entry)) == "queued"
        finally:
            if not admitted:
                snapshot = session.snapshot() if session is not None else None
                owned = snapshot is not None and (
                    (snapshot.current is not None and snapshot.current.primary == reference)
                    or any(item.primary == reference for item in snapshot.queued)
                )
                if not owned:
                    self.attachment_resolver.discard(reference)

    @playback_request(batch=True)
    async def _handle_spotify_playlist(self, ctx: commands.Context, playlist_id: str) -> None:
        if not await self._spotify_ready():
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_SPOTIFY))
            return
        if self._spotify_auth_manager is None:
            await ctx.send(
                embed=_error_embed(
                    "Spotify playlist imports require user OAuth. "
                    "Use `[p]setup spotifylogin`."
                )
            )
            return
        try:
            meta = await self._run_spotify(
                lambda client: client.playlist(playlist_id, fields="name,images"),
                timeout=15.0,
            )
            req = current_request(self, ctx)
            cancel_token = _ACTIVE_BATCH_CANCEL.set(req.batch if req is not None else None)
            try:
                items = await self._fetch_all_spotify_tracks(playlist_id)
            finally:
                _ACTIVE_BATCH_CANCEL.reset(cancel_token)
            thumb = _first_image_url(meta.get("images"))
            await self._process_track_list(
                ctx, items, meta.get("name", "Spotify Playlist"),
                _spotify_item_to_query, color=COLOR_GREEN, thumbnail_url=thumb,
                provider="Spotify",
            )
        except Exception as error:
            _log_provider_failure("Spotify", "playlist import", error)
            await ctx.send(embed=_error_embed(Messages.ERROR_FETCH_FAILED))

    @playback_request()
    async def _handle_spotify_track(self, ctx: commands.Context, track_id: str) -> None:
        if not await self._spotify_ready():
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_SPOTIFY))
            return
        try:
            item = await self._run_spotify(
                lambda client: client.track(track_id),
                timeout=15.0,
            )
            isrc = (item.get("external_ids", {}) or {}).get("isrc")
            if isrc:
                track = await self.tidal.get_track_by_isrc(isrc)
                if track:
                    await self._load_and_queue_track(ctx, track)
                    return
            filter_remixes = await self.config.guild(ctx.guild).filter_remixes()
            candidate = _spotify_album_item_to_query(item)
            results = await self.tidal.search(candidate.query, filter_remixes=filter_remixes)
            matched = select_best_tidal_track(candidate, results)
            if matched:
                await self._load_and_queue_track(ctx, matched)
            else:
                await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
        except Exception as error:
            _log_provider_failure("Spotify", "track import", error)
            await ctx.send(embed=_error_embed(Messages.ERROR_FETCH_FAILED))

    @playback_request(batch=True)
    async def _handle_spotify_album(self, ctx: commands.Context, album_id: str) -> None:
        if not await self._spotify_ready():
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_SPOTIFY))
            return
        try:
            album_meta = await self._run_spotify(
                lambda client: client.album(album_id),
                timeout=15.0,
            )
            req = current_request(self, ctx)
            cancel_token = _ACTIVE_BATCH_CANCEL.set(req.batch if req is not None else None)
            try:
                items, album_name = await self._fetch_all_spotify_album_tracks(album_id, album_meta)
            finally:
                _ACTIVE_BATCH_CANCEL.reset(cancel_token)
            thumb = _first_image_url(album_meta.get("images"))
            await self._process_track_list(
                ctx, items, album_name,
                _spotify_album_item_to_query, color=COLOR_GREEN, thumbnail_url=thumb,
                provider="Spotify",
            )
        except Exception as error:
            _log_provider_failure("Spotify", "album import", error)
            await ctx.send(embed=_error_embed(Messages.ERROR_FETCH_FAILED))

    @playback_request()
    async def _handle_youtube_playlist(self, ctx: commands.Context, playlist_id: str) -> None:
        session = await self._prepare_playback_session(ctx)
        if session is None:
            return
        guild_id = ctx.guild.id
        stop_generation = self._stop_generations[guild_id]
        cancel = self._claim_batch(guild_id)
        if cancel is None:
            await ctx.send(embed=_error_embed(Messages.ERROR_BATCH_IN_PROGRESS))
            return
        message: discord.Message | None = None
        queued = skipped = total = 0
        status = "Cancelled"
        capacity_hit = False
        truncated = False
        no_tracks = False
        try:
            message = await ctx.send(embed=discord.Embed(title="Importing YouTube playlist", color=COLOR_RED))
            videos: list[YouTubeVideoMetadata] = []
            if await self._youtube_ready():
                try:
                    cancel_token = _ACTIVE_BATCH_CANCEL.set(cancel)
                    try:
                        items, truncated = await self._fetch_all_youtube_tracks(playlist_id)
                    finally:
                        _ACTIVE_BATCH_CANCEL.reset(cancel_token)
                    for item in items:
                        try:
                            snippet = item["snippet"]
                            videos.append(self._youtube_snippet_metadata(snippet["resourceId"]["videoId"], snippet))
                        except (KeyError, TypeError, ValueError):
                            continue
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    _log_provider_failure("YouTube", "playlist API", error)
            if not videos and not cancel.is_set():
                videos = list(await self.youtube_resolver.fetch_playlist(playlist_id, 100))
                # The keyless resolver stops at 100 entries, so reaching that
                # bound means the playlist may hold more.
                truncated = len(videos) >= 100
            deduplicated: dict[str, YouTubeVideoMetadata] = {}
            for video in videos:
                if video.title.casefold() not in YOUTUBE_SKIP_TITLES:
                    deduplicated.setdefault(video.video_id, video)
            videos = list(deduplicated.values())[:MAX_ITEMS]
            total = len(videos)
            session_current = await self.backend.get(guild_id) is session
            # A playlist that resolved to nothing usable is a failure, not a
            # successful "Queued 0/0" import. A stop, shutdown, or session
            # change during resolution stays on the interrupted path.
            no_tracks = (
                total == 0
                and not cancel.is_set()
                and not self._closing
                and stop_generation == self._stop_generations[guild_id]
                and session_current
            )
            async def entries() -> AsyncIterator[PlaybackEntry | BaseException]:
                for start in range(0, total, SEARCH_BATCH_SIZE):
                    batch = await asyncio.gather(
                        *(self._youtube_entry(video, ctx.author.id)
                          for video in videos[start:start + SEARCH_BATCH_SIZE]),
                        return_exceptions=True,
                    )
                    for entry in batch:
                        yield entry

            queued, skipped, capacity_hit, interrupted = await self._admit_collection_entries(
                ctx, session, entries(),
                guild_id=guild_id, stop_generation=stop_generation, cancel=cancel,
                message=message, title="Importing YouTube playlist",
                color=COLOR_RED, total=total,
            )
            if total == 0 and not no_tracks:
                # Nothing was yielded, so the stream could not report the stop
                # or session change that made the empty result unusable.
                interrupted = True
            status = self._import_status(interrupted, cancel, capacity=capacity_hit)
            if queued:
                await self._refresh_controller(guild_id, force=True)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            status = "Failed"
            _log_provider_failure("YouTube", "playlist import", error)
            await ctx.send(embed=_error_embed(Messages.ERROR_FETCH_FAILED))
        finally:
            if no_tracks and message is not None:
                try:
                    await message.edit(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
                except Exception:
                    pass
            else:
                await self._edit_import_status(
                    message, "YouTube playlist", status,
                    queued=queued, total=total, skipped=skipped, color=COLOR_RED,
                    pending=max(0, total - queued - skipped), capacity=capacity_hit,
                    partial=truncated,
                )
            self._release_batch(guild_id, cancel)

    @commands.hybrid_command(name="tidalsearch")
    @commands.guild_only()
    @playback_request()
    @commands.dynamic_cooldown(playback_cooldown, commands.BucketType.user)
    async def tsearch(self, ctx: commands.Context, *, query: str):
        """Search Tidal and choose from top results."""
        await self._defer(ctx)
        query = query.strip()
        if not query or len(query) > 300 or any(unicodedata.category(char) == "Cc" for char in query):
            await self._reply(ctx, "Search terms must be 1–300 characters and contain no control characters.")
            return
        channel = getattr(getattr(ctx.author, "voice", None), "channel", None)
        if channel is None:
            await ctx.send(embed=_error_embed("Join a voice channel first."))
            return
        if not await self.check_ready(ctx):
            return
        filter_remixes = await self.config.guild(ctx.guild).filter_remixes()
        results = await self.tidal.search(query, filter_remixes=filter_remixes)
        if not results:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
            return
        selected = await self._interactive_select(ctx, results)
        if selected:
            await self._load_and_queue_track(ctx, selected)

    @commands.hybrid_command(name="now")
    @commands.guild_only()
    @commands.dynamic_cooldown(playback_cooldown, commands.BucketType.user)
    async def tnowplaying(self, ctx: commands.Context):
        """Resend the current native playback controller."""
        await self._defer(ctx)
        session = await self.backend.get(ctx.guild.id)
        if session is None:
            await ctx.send(embed=_error_embed(Messages.ERROR_NOT_PLAYING))
            return
        snapshot = session.snapshot()
        current = snapshot.current
        if current is None:
            await ctx.send(embed=_error_embed(Messages.ERROR_NOT_PLAYING))
            return
        author = getattr(ctx, "author", None)
        if author is not None:
            author_channel = getattr(getattr(author, "voice", None), "channel", None)
            if author_channel is None or author_channel.id != snapshot.channel_id:
                await self._reply(ctx, "Join my voice channel to control playback.")
                return
        self._playback_channels[ctx.guild.id] = ctx.channel
        self._current_entries[ctx.guild.id] = current
        self._current_meta[ctx.guild.id] = current.meta
        self._controller_meta[ctx.guild.id] = current.meta
        refreshed = await self._resend_controller_for_track_start(
            guild_id=ctx.guild.id, ctx=ctx,
        )
        if not refreshed:
            await ctx.send(embed=_error_embed("Could not refresh the player panel. Playback may have changed."))
        elif not snapshot.paused:
            self._schedule_controller_progress(ctx.guild.id)

    @commands.hybrid_command(name="queue")
    @commands.guild_only()
    async def tqueue(self, ctx: commands.Context):
        """Show the native queue independently of TIDAL login."""
        await self._defer(ctx)
        session = await self.backend.get(ctx.guild.id)
        snapshot = session.snapshot() if session is not None else PlaybackSnapshot(None, (), False, None)
        view = QueueView(self, ctx.guild.id, snapshot)
        self._queue_views.add(view)
        try:
            view.message = await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
        except BaseException:
            self._queue_views.discard(view)
            view.stop()
            raise

    @commands.hybrid_command(name="tfilter")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def tfilter(self, ctx: commands.Context):
        """Toggle the remix/TikTok track filter."""
        current = await self.config.guild(ctx.guild).filter_remixes()
        await self.config.guild(ctx.guild).filter_remixes.set(not current)
        msg = Messages.SUCCESS_FILTER_DISABLED if current else Messages.SUCCESS_FILTER_ENABLED
        await ctx.send(embed=_success_embed(msg))

    @commands.hybrid_command(name="tinteractive")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def tinteractive(self, ctx: commands.Context):
        """Toggle interactive search mode."""
        current = await self.config.guild(ctx.guild).interactive_search()
        await self.config.guild(ctx.guild).interactive_search.set(not current)
        msg = Messages.SUCCESS_INTERACTIVE_DISABLED if current else Messages.SUCCESS_INTERACTIVE_ENABLED
        await ctx.send(embed=_success_embed(msg))

    @commands.hybrid_group(name="tplaylist", fallback="help", invoke_without_command=True)
    @commands.is_owner()
    async def tpl(self, ctx: commands.Context):
        """Manage your Tidal playlists."""
        await self._reply(ctx, "TIDAL playlists: list, create, add, remove, play. Use help tplaylist for details.")

    @tpl.command(name="list")
    @commands.is_owner()
    async def tpl_list(self, ctx: commands.Context):
        """List your Tidal playlists."""
        if not await self.check_ready(ctx):
            return
        playlists = await self.tidal.get_user_playlists()
        if not playlists:
            await ctx.send(embed=_error_embed("No playlists found."))
            return
        pages = []
        for start in range(0, len(playlists), TPL_LIST_PAGE_SIZE):
            chunk = playlists[start:start + TPL_LIST_PAGE_SIZE]
            desc = "\n".join(
                f"`{start + i + 1}.` {escape_display(getattr(p, 'name', 'Unnamed'), 60)}"
                for i, p in enumerate(chunk)
            )
            embed = discord.Embed(
                title=f"Your Tidal Playlists ({len(playlists)} total)",
                description=desc,
                color=COLOR_TEAL,
            )
            pages.append(embed)
        if len(pages) == 1:
            await ctx.send(embed=pages[0])
        else:
            await SimpleMenu(pages).start(ctx)

    @tpl.command(name="create")
    @commands.is_owner()
    async def tpl_create(self, ctx: commands.Context, *, name: str):
        """Create a new Tidal playlist."""
        if not await self.check_ready(ctx):
            return
        pl = await self.tidal.create_user_playlist(name)
        if pl:
            await ctx.send(embed=_success_embed(f"Created playlist: **{escape_display(name, 60)}**"), allowed_mentions=discord.AllowedMentions.none())
        else:
            await ctx.send(embed=_error_embed(Messages.ERROR_PLAYLIST_WRITE_FAILED))

    @tpl.command(name="add")
    @commands.is_owner()
    @commands.guild_only()
    async def tpl_add(self, ctx: commands.Context, playlist_id: str, *, query: str):
        """Add a track (by search or ISRC) to one of your playlists."""
        query = query.strip()
        if not await self.check_ready(ctx):
            return
        pl = await self.tidal.get_user_playlist_by_id(playlist_id)
        if not pl:
            await ctx.send(embed=_error_embed(Messages.ERROR_NOT_USER_PLAYLIST))
            return
        track = None
        if ISRC_PATTERN.match(query):
            isrc = ISRC_PATTERN.match(query).group(1).upper()
            track = await self.tidal.get_track_by_isrc(isrc)
        if not track:
            filter_remixes = await self.config.guild(ctx.guild).filter_remixes()
            results = await self.tidal.search(query, filter_remixes=filter_remixes)
            if results:
                # Match the query like every other search path instead of
                # grabbing the first result, which is often a cover or remix.
                track = select_best_tidal_track(query, results)
        if not track:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
            return
        track_id = getattr(track, "id", None)
        if not track_id:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TRACKS_FOUND))
            return
        ok = await self.tidal.add_track_to_playlist(pl, track_id)
        if ok:
            name = getattr(track, "name", str(track_id))
            await ctx.send(embed=_success_embed(f"Added **{escape_display(name, 60)}** to playlist."), allowed_mentions=discord.AllowedMentions.none())
        else:
            await ctx.send(embed=_error_embed(Messages.ERROR_PLAYLIST_WRITE_FAILED))

    @tpl.command(name="remove")
    @commands.is_owner()
    async def tpl_remove(self, ctx: commands.Context, playlist_id: str, track_id: int):
        """Remove a track by ID from one of your playlists."""
        if not await self.check_ready(ctx):
            return
        pl = await self.tidal.get_user_playlist_by_id(playlist_id)
        if not pl:
            await ctx.send(embed=_error_embed(Messages.ERROR_NOT_USER_PLAYLIST))
            return
        ok = await self.tidal.remove_track_from_playlist(pl, track_id)
        if ok:
            await ctx.send(embed=_success_embed(f"Removed track `{track_id}` from playlist."))
        else:
            await ctx.send(embed=_error_embed(Messages.ERROR_PLAYLIST_WRITE_FAILED))

    @tpl.command(name="play")
    @commands.is_owner()
    @commands.guild_only()
    @playback_request(batch=True)
    async def tpl_play(self, ctx: commands.Context, playlist_id: str):
        """Queue one of your Tidal playlists."""
        if not await self.check_ready(ctx):
            return
        pl = await self.tidal.get_user_playlist_by_id(playlist_id)
        if not pl:
            await ctx.send(embed=_error_embed(Messages.ERROR_NOT_USER_PLAYLIST))
            return
        tracks = await self.tidal.get_items(pl)
        await self._process_track_list(ctx, tracks, getattr(pl, "name", playlist_id), lambda t: t, COLOR_TEAL)

    @commands.hybrid_group(name="setup", fallback="help", invoke_without_command=True)
    @commands.is_owner()
    async def tidalsetup(self, ctx: commands.Context):
        """Configure Tidal, Spotify, and YouTube access (bot owner only)."""
        await self._reply(ctx, "Setup: doctor, repair, login, logout, status, spotify, spotifylogin, spotifystatus, spotifylogout, youtube.")

    @tidalsetup.command(name="doctor")
    @commands.is_owner()
    async def tidalsetup_doctor(self, ctx: commands.Context) -> None:
        """Check native voice dependencies without accessing credentials."""
        from .playback.diagnostics import collect_diagnostics
        report = await collect_diagnostics(
            self.bot, self.backend, self.source_factory,
            tidal_authenticated=self.tidal._login_cache, guild=ctx.guild,
            deno_locator=self._native_deno_path,
            managed_deno_version=DENO_VERSION if self.runtime.locate("deno") else None,
        )
        await ctx.send(report.replace("[p]", ctx.clean_prefix))

    @tidalsetup.command(name="repair")
    @commands.is_owner()
    async def tidalsetup_repair(self, ctx: commands.Context) -> None:
        """Install and validate pinned FFmpeg and Deno in persistent cog data.

        Bot owner only. Downloads approximately 150-190 MB on supported hosts.
        No server access is required. Wait for completion, then reload this cog.
        Playback and doctor never trigger this installation automatically.
        """
        if self._closing:
            await ctx.send("TidalPlayerExp is unloading; load it before requesting repair.")
            return
        await ctx.send(
            "Checking/installing the cog-local FFmpeg and Deno runtime. "
            "This can take a few minutes; please wait before reloading the cog."
        )
        try:
            await self.runtime.repair()
        except RuntimeRepairError as error:
            # Never quote download URLs, local paths, or child-process output.
            code = error.code
            safe_code = (
                code if isinstance(code, str) and code.isascii()
                and code.replace("_", "").isalnum() and len(code) <= 64
                else "runtime_error"
            )
            log.warning("Native runtime repair failed (%s).", safe_code)
            await ctx.send(
                f"Native runtime repair failed ({safe_code}); the previous runtime was not replaced. "
                "Check available disk space, outbound HTTPS access, and executable permissions."
            )
            return
        except Exception as error:
            _log_provider_failure("Native runtime", "repair", error)
            await ctx.send("Native runtime repair failed; no successful installation was confirmed.")
            return
        message = (
            "FFmpeg and Deno passed validation. Run "
            f"`{ctx.clean_prefix}reload TidalPlayerExp`, then `{ctx.clean_prefix}setup doctor` "
            "and retry playback. No bot or server restart is needed."
        )
        if os.environ.get("IMAGEIO_FFMPEG_EXE"):
            message += " An administrator's IMAGEIO_FFMPEG_EXE override still takes precedence over managed FFmpeg."
        await ctx.send(message)

    @tidalsetup.command(name="spotify")
    @commands.is_owner()
    async def tidalsetup_spotify(self, ctx: commands.Context):
        """Open Red's secure modal for Spotify API credentials."""
        view = SetApiView(
            default_service="spotify",
            default_keys={"client_id": "", "client_secret": ""},
        )
        await ctx.send(
            embed=discord.Embed(
                title="Spotify API setup",
                description=(
                    "Create an app in the Spotify Developer Dashboard, then use the button "
                    "below to enter its client ID and client secret securely. Spotify requires "
                    "the app owner to have Premium while the app is in Development Mode."
                ),
                color=COLOR_GREEN,
            ),
            view=view,
        )

    @tidalsetup.command(name="spotifylogin")
    @commands.is_owner()
    async def tidalsetup_spotifylogin(self, ctx: commands.Context):
        """Authorize the Spotify account used for playlist imports."""
        if not SPOTIFY_AVAILABLE:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_SPOTIFY))
            return
        try:
            authorize_url, state = await self._begin_spotify_login(ctx.author.id)
            previous_view = self._spotify_login_views.pop(ctx.author.id, None)
            if previous_view is not None:
                previous_view.stop()
            view = SpotifyLoginView(self, ctx.author.id, state)
            self._spotify_login_views[ctx.author.id] = view
            await ctx.author.send(
                "Open this URL and authorize Spotify:\n"
                f"<{authorize_url}>\n\n"
                "After Spotify redirects you, the local page may fail to load because "
                "this bot is hosted remotely. Copy the complete URL from your browser, "
                "then press **Finish Spotify login** below and paste it.",
                view=view,
            )
        except SpotifyLoginError as error:
            await ctx.send(embed=_error_embed(str(error)))
            return
        except discord.HTTPException:
            self._clear_spotify_login(ctx.author.id)
            await ctx.send(
                embed=_error_embed("I could not DM you. Enable DMs and try again.")
            )
            return
        except Exception as error:
            self._clear_spotify_login(ctx.author.id)
            _log_provider_failure("Spotify", "OAuth start", error)
            await ctx.send(
                embed=_error_embed("Could not start Spotify authentication.")
            )
            return
        except BaseException:
            self._clear_spotify_login(ctx.author.id)
            raise
        await ctx.send(embed=_success_embed("Check your DMs to finish Spotify login."))

    @tidalsetup.command(name="spotifystatus")
    @commands.is_owner()
    async def tidalsetup_spotifystatus(self, ctx: commands.Context):
        """Check Spotify app and user authentication status."""
        if self._spotify_auth_manager is not None and self.sp is not None:
            await ctx.send(embed=_success_embed("Spotify user session is active."))
        elif self.sp is not None:
            await ctx.send(
                embed=_error_embed(
                    "Spotify app credentials are configured, but user OAuth is not connected. "
                    "Use `[p]setup spotifylogin`."
                )
            )
        else:
            await ctx.send(
                embed=_error_embed(
                    "Spotify is not configured. Use `[p]setup spotify` first."
                )
            )

    @tidalsetup.command(name="spotifylogout")
    @commands.is_owner()
    async def tidalsetup_spotifylogout(self, ctx: commands.Context):
        """Remove Spotify user authorization while keeping app credentials."""
        for owner_id in tuple(self._spotify_login_states):
            self._clear_spotify_login(owner_id)
        async with self._spotify_commit_lock:
            await self.bot.remove_shared_api_tokens("spotify", "refresh_token")
            await self._initialize_spotify_locked()
        await ctx.send(embed=_success_embed("Spotify user session logged out."))

    @tidalsetup.command(name="youtube")
    @commands.is_owner()
    async def tidalsetup_youtube(self, ctx: commands.Context):
        """Open Red's secure modal for a YouTube Data API key."""
        view = SetApiView(
            default_service="youtube",
            default_keys={"api_key": ""},
        )
        await ctx.send(
            embed=discord.Embed(
                title="YouTube API setup",
                description=(
                    "Enable YouTube Data API v3 in a Google Cloud project, then use the button "
                    "below to enter its API key securely."
                ),
                color=COLOR_RED,
            ),
            view=view,
        )

    @tidalsetup.command(name="login")
    @commands.is_owner()
    async def tidalsetup_login(self, ctx: commands.Context):
        """Start the Tidal device-code OAuth flow."""
        if not TIDALAPI_AVAILABLE:
            await ctx.send(embed=_error_embed(Messages.ERROR_NO_TIDALAPI))
            return
        session = self.tidal.session
        if session is None:
            await ctx.send(embed=_error_embed("Tidal client is unavailable. Reload TidalPlayerExp."))
            return
        try:
            login_url, future = await self.tidal._run_blocking(
                session.login_oauth, timeout=15.0
            )
            try:
                await ctx.author.send(
                    f"Open this URL to authenticate with Tidal:\n<{login_url.verification_uri_complete}>\n"
                    f"You have {login_url.expires_in} seconds."
                )
            except discord.Forbidden:
                if hasattr(future, "cancel"):
                    future.cancel()
                await ctx.send(embed=_error_embed(
                    "I could not DM you the Tidal login link. Allow direct messages "
                    "from this server and try again; a pending login expires on its own."
                ))
                return
            await ctx.send(embed=_success_embed("Check your DMs for the Tidal login link."))
            await self.tidal._await_device_login(future, login_url)
            def _get_state():
                return (
                    session.expiry_time,
                    session.token_type,
                    session.access_token,
                    session.refresh_token,
                )
            expiry_time, token_type, access, refresh = await self.tidal._run_blocking(_get_state, timeout=5.0)
            expiry_aware = _ensure_aware(expiry_time) if expiry_time else None
            snapshot = TokenSnapshot(
                token_type=token_type,
                access_token=access,
                refresh_token=refresh,
                expiry_time=int(expiry_aware.timestamp()) if expiry_aware else 0,
            )
            # Logout owns the same lock and replaces the SDK session. A late
            # device-login worker must not restore credentials after it returns.
            async with self.tidal._refresh_lock:
                if self._closing or self.tidal.session is not session:
                    await ctx.send(embed=_error_embed("Tidal login was cancelled. Start login again if needed."))
                    return
                await self.tokens.replace(snapshot)
                self.tidal.invalidate_login_cache()
            self.tidal.start_refresh_loop()
            await ctx.send(embed=_success_embed("Tidal authentication successful!"))
        except asyncio.TimeoutError:
            await ctx.send(embed=_error_embed("Authentication timed out. Please try again."))
        except Exception as error:
            _log_provider_failure("Tidal", "OAuth login", error)
            await ctx.send(embed=_error_embed("Authentication failed. Check logs for details."))

    @tidalsetup.command(name="logout")
    @commands.is_owner()
    async def tidalsetup_logout(self, ctx: commands.Context):
        """Clear stored Tidal tokens."""
        await self.tidal.logout()
        await ctx.send(embed=_success_embed(Messages.SUCCESS_TOKENS_CLEARED))

    @tidalsetup.command(name="status")
    @commands.is_owner()
    async def tidalsetup_status(self, ctx: commands.Context):
        """Check Tidal authentication status."""
        logged_in = await self.tidal.is_logged_in()
        if logged_in:
            await ctx.send(embed=_success_embed("Tidal session is active."))
        else:
            await ctx.send(embed=_error_embed("Not authenticated. Use `[p]setup login`."))


async def setup(bot: Red) -> None:
    """Register the cog and release resources if Red rejects registration."""
    log.info("TidalPlayerExp startup: constructing cog")
    cog = TidalPlayerExp(bot)
    try:
        await bot.add_cog(cog)
    except BaseException:
        if not cog._closing:
            try:
                await cog.cog_unload()
            except Exception as error:
                _log_provider_failure("TidalPlayerExp", "registration cleanup", error)
        raise
    log.info("TidalPlayerExp startup: cog registered")
