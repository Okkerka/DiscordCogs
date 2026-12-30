"""Coalesced, cached, and race-safe TIDAL API handler."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import Any, Dict, List, Optional, Tuple

try:
    import tidalapi  # type: ignore[import-not-found,import-untyped]
    TIDALAPI_AVAILABLE = True
except ImportError:
    tidalapi = None  # type: ignore[assignment]
    TIDALAPI_AVAILABLE = False

try:
    from tidalapi.media import Track as TidalTrack  # type: ignore[import-not-found,import-untyped]
    TIDAL_MODELS_AVAILABLE = True
except ImportError:
    TidalTrack = None  # type: ignore[assignment]
    TIDAL_MODELS_AVAILABLE = False

from ..domain.identity import normalize_identity_text, strip_invisible_fillers
from ..domain.models import PageResult as _PageResult
from ..domain.normalization import FILTER_REGEX, ensure_aware as _ensure_aware, utc_now as _utc_now
from ..playback.telemetry import track_optional
from ._runtime import BoundedBlockingExecutor, await_detached
from .tokens import TokenService, TokenSnapshot

log = logging.getLogger("red.tidalplayerexp")

API_SEMAPHORE_LIMIT = 4
TIDAL_EXECUTOR_WORKERS = 4
LOGIN_CACHE_TTL = 300.0
FORCED_REFRESH_GRACE = 5.0
LOGIN_CHECK_TIMEOUT = 10.0
LOGIN_CHECK_RETRIES = 2
DEVICE_LOGIN_TIMEOUT = 300.0
DEVICE_LOGIN_POLL_INTERVAL = 1.0
PAGINATION_LIMIT = 100
MAX_ITEMS = 1000
RATELIMIT_BACKOFF_BASE = 2.0
RATELIMIT_BACKOFF_MAX = 30.0
RATELIMIT_MAX_RETRIES = 4

_CACHE_MISS = object()
_CACHE_CAPS: Dict[str, int] = {
    "search": 200,
    "rec_search": 256,
    "track": 500,
    "isrc": 500,
    "album": 100,
    "playlist": 100,
    "mix": 50,
    "video": 100,
}


def _tp_attr(name: str, default: Any) -> Any:
    """Honor monkeypatches applied to TidalPlayerExp.tidalplayer in tests."""
    tp = sys.modules.get("TidalPlayerExp.tidalplayer")
    if tp is not None and hasattr(tp, name):
        return getattr(tp, name)
    return default


def log_provider_failure(provider: str, operation: str, error: BaseException) -> None:
    """Log only the failing provider operation and exception type (never secrets)."""
    log.warning("%s %s failed (%s)", provider, operation, type(error).__name__)


def discard_task_exception(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()


def _harden_session_timeouts(session: Any, timeout: float = 15.0) -> None:
    """Attach a default request timeout to tidalapi's requests.Session."""
    req_session = getattr(session, "request_session", None)
    if req_session is None or getattr(req_session, "_tidalplayer_timeout_wrapped", False):
        return
    orig_request = getattr(req_session, "request", None)
    if not callable(orig_request):
        return

    def _wrapped_request(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", timeout)
        return orig_request(*args, **kwargs)

    try:
        req_session.request = _wrapped_request
        req_session._tidalplayer_timeout_wrapped = True
    except (AttributeError, TypeError):
        pass


def is_tidal_track(obj: Any) -> bool:
    if _tp_attr("TIDAL_MODELS_AVAILABLE", TIDAL_MODELS_AVAILABLE) and (
        track_cls := _tp_attr("TidalTrack", TidalTrack)
    ) is not None:
        return isinstance(obj, track_cls)
    return (
        hasattr(obj, "id")
        and hasattr(obj, "duration")
        and (hasattr(obj, "get_stream") or hasattr(obj, "get_url"))
    )


class TidalHandler:
    __slots__ = (
        "bot", "tokens", "session", "_refresh_task", "api_semaphore",
        "bg_semaphore", "_login_cache", "_login_cache_time", "_last_forced_refresh",
        "_cache", "_inflight", "_refresh_lock", "_runner", "_telemetry",
    )

    def __init__(self, bot: Any, tokens: TokenService, *, telemetry: Any = None):
        self.bot = bot
        self.tokens = tokens
        self._telemetry = telemetry
        tidal_mod = _tp_attr("tidalapi", tidalapi)
        avail = _tp_attr("TIDALAPI_AVAILABLE", TIDALAPI_AVAILABLE)
        self.session: Optional[Any] = tidal_mod.Session() if avail and tidal_mod is not None else None
        if self.session is not None:
            _harden_session_timeouts(self.session)
        self._refresh_task: Optional[asyncio.Task[Any]] = None
        self.api_semaphore = asyncio.Semaphore(API_SEMAPHORE_LIMIT)
        self.bg_semaphore = asyncio.Semaphore(2)
        self._login_cache: Optional[bool] = None
        self._last_forced_refresh = 0.0
        self._login_cache_time: float = 0.0
        self._cache: Dict[str, OrderedDict[str, Tuple[Any, float]]] = {}
        self._inflight: Dict[Tuple[str, str], asyncio.Task[Any]] = {}
        self._refresh_lock = asyncio.Lock()
        self._runner = BoundedBlockingExecutor(
            max_workers=TIDAL_EXECUTOR_WORKERS, thread_name_prefix="tidal_io"
        )

    @property
    def _executor(self) -> Any:
        return self._runner.executor

    @_executor.setter
    def _executor(self, value: Any) -> None:
        self._runner.executor = value

    @property
    def _executor_slots(self) -> asyncio.BoundedSemaphore:
        return self._runner.slots

    def _get_cached(self, category: str, key: str, *, record_miss: bool = True) -> Any:
        bucket = self._cache.get(category)
        if bucket is None:
            if record_miss and self._telemetry is not None and category in {"search", "rec_search", "track", "isrc"}:
                self._telemetry.incr("cache", f"{category}_miss")
            return _CACHE_MISS
        entry = bucket.get(key)
        if entry is None:
            if record_miss and self._telemetry is not None and category in {"search", "rec_search", "track", "isrc"}:
                self._telemetry.incr("cache", f"{category}_miss")
            return _CACHE_MISS
        value, expiry = entry
        now = asyncio.get_running_loop().time()
        if now > expiry:
            del bucket[key]
            if record_miss and self._telemetry is not None and category in {"search", "rec_search", "track", "isrc"}:
                self._telemetry.incr("cache", f"{category}_miss")
            return _CACHE_MISS
        bucket.move_to_end(key)
        if self._telemetry is not None and category in {"search", "rec_search", "track", "isrc"}:
            self._telemetry.incr("cache", f"{category}_hit")
        return value

    def _set_cached(self, category: str, key: str, value: Any, ttl: float) -> None:
        if category not in self._cache:
            self._cache[category] = OrderedDict()
        bucket = self._cache[category]
        cache_caps = _tp_attr("_CACHE_CAPS", _CACHE_CAPS)
        cap = cache_caps.get(category, 200)
        now = asyncio.get_running_loop().time()
        # Sweep up to a bounded slice of expired head entries so stale graphs
        # (including 30s negative caches) are reclaimed without scanning everything.
        for _ in range(min(8, len(bucket))):
            oldest_key, (_, oldest_exp) = next(iter(bucket.items()))
            if now <= oldest_exp:
                break
            del bucket[oldest_key]
        if key in bucket:
            bucket.move_to_end(key)
        elif len(bucket) >= cap:
            expired_keys = [k for k, (_, exp) in bucket.items() if now > exp]
            for expired_key in expired_keys:
                del bucket[expired_key]
            while len(bucket) >= cap:
                bucket.popitem(last=False)
        bucket[key] = (value, now + ttl)

    def prime_track_cache(self, track: Any, ttl: float = 3600.0) -> None:
        """Seed track cache from search/playlist results to avoid a second GET."""
        if not self.session or track is None:
            return
        track_id = getattr(track, "id", None)
        if track_id is None:
            return
        key = str(track_id)
        if key:
            self._set_cached("track", key, track, ttl)

    async def _coalesce(
        self,
        category: str,
        key: str,
        operation: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Share one in-flight provider request between equivalent callers."""
        inflight_key = (category, key)
        task = self._inflight.get(inflight_key)
        if self._telemetry is not None:
            self._telemetry.incr("cache", "coalesce_hit" if task is not None else "coalesce_miss")
        if task is None:
            task = asyncio.create_task(operation(), name=f"tidalplayer-{category}")
            self._inflight[inflight_key] = task

            def _cleanup(completed: asyncio.Task[Any]) -> None:
                if self._inflight.get(inflight_key) is completed:
                    self._inflight.pop(inflight_key, None)
                if not completed.cancelled():
                    completed.exception()

            task.add_done_callback(_cleanup)
        return await await_detached(task)

    async def _cached_lookup(
        self,
        category: str,
        key: str,
        fetcher: Callable[[], Awaitable[Any]],
        *,
        default: Any = None,
    ) -> Any:
        """Check session and cache BEFORE spawning a coalesced task."""
        session = self.session
        if not session:
            return default
        cached = self._get_cached(category, key)
        if cached is not _CACHE_MISS:
            return cached
        return await self._coalesce(category, key, fetcher)

    async def _run_blocking(self, func: Callable[[], Any], timeout: float = 10.0) -> Any:
        return await self._runner.run(func, timeout=timeout)

    async def _await_device_login(self, future: Any, login_url: Any) -> None:
        expires_in = getattr(login_url, "expires_in", None)
        budget = float(expires_in) if isinstance(expires_in, (int, float)) and expires_in > 0 else DEVICE_LOGIN_TIMEOUT
        deadline = asyncio.get_running_loop().time() + min(budget, DEVICE_LOGIN_TIMEOUT)
        while not future.done():
            if asyncio.get_running_loop().time() >= deadline:
                raise asyncio.TimeoutError
            poll = _tp_attr("DEVICE_LOGIN_POLL_INTERVAL", DEVICE_LOGIN_POLL_INTERVAL)
            await asyncio.sleep(poll)
        future.result()

    async def _run_with_backoff(
        self,
        func: Callable[[], Any],
        timeout: float = 10.0,
        *,
        semaphore: Optional[asyncio.Semaphore] = None,
    ) -> Any:
        delay = RATELIMIT_BACKOFF_BASE
        last_exc: Optional[Exception] = None
        retried_after_401 = False
        for attempt in range(RATELIMIT_MAX_RETRIES):
            try:
                if semaphore is None:
                    return await self._run_blocking(func, timeout=timeout)
                async with semaphore:
                    return await self._run_blocking(func, timeout=timeout)
            except Exception as e:
                last_exc = e
                status = getattr(e, "status", None) or getattr(e, "status_code", None)
                if status is None and hasattr(e, "response") and e.response is not None:
                    status = getattr(e.response, "status_code", None)
                is_unauthorized = status == 401
                if is_unauthorized:
                    if not retried_after_401 and attempt < RATELIMIT_MAX_RETRIES - 1:
                        retried_after_401 = True
                        if self._telemetry is not None:
                            self._telemetry.incr("tidal_retry", "auth_401")
                            self._telemetry.record_event("tidal", "auth_401_retry", outcome="warning")
                        log.warning("Encountered 401 Unauthorized from Tidal API. Attempting token refresh...")
                        refreshed = await self.refresh_tokens(force=True)
                        if refreshed:
                            log.info("Token refresh succeeded after 401, retrying...")
                            continue
                        log.error("Token refresh failed after 401. Session is invalid.")
                    raise
                exc_type = type(e).__name__.lower()
                is_ratelimit = (
                    status == 429
                    or "toomanyrequests" in exc_type or "ratelimit" in exc_type
                )
                if not is_ratelimit and status is None:
                    err_str = str(e).lower()
                    is_ratelimit = (
                        "429" in err_str or "too many requests" in err_str
                        or "rate limit" in err_str or "ratelimit" in err_str
                    )
                if is_ratelimit and attempt < RATELIMIT_MAX_RETRIES - 1:
                    wait = min(delay, RATELIMIT_BACKOFF_MAX)
                    if self._telemetry is not None:
                        self._telemetry.incr("tidal_retry", "rate_limited")
                        self._telemetry.record_event(
                            "tidal", "rate_limited", outcome="warning", detail=f"attempt_{attempt + 1}"
                        )
                    log.warning(f"Rate limited by Tidal, retrying in {wait:.1f}s (attempt {attempt + 1})")
                    await asyncio.sleep(wait)
                    delay *= 2
                else:
                    raise
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("_run_with_backoff exhausted retries with no exception captured")

    def _session_token_snapshot(self, session: Any | None = None) -> TokenSnapshot:
        session = session if session is not None else self.session
        expiry = session.expiry_time
        snapshot = TokenSnapshot(
            token_type=session.token_type,
            access_token=session.access_token,
            refresh_token=session.refresh_token,
            expiry_time=int(_ensure_aware(expiry).timestamp()) if expiry else 0,
        )
        if not snapshot.is_complete:
            raise RuntimeError("Tidal returned an incomplete credential set")
        return snapshot

    async def initialize(self, creds: Dict[str, Any]) -> None:
        self._login_cache = False
        self._login_cache_time = asyncio.get_running_loop().time()
        session = self.session
        if not session or not creds.get("access_token"):
            return
        try:
            expiry = (
                datetime.fromtimestamp(creds["expiry_time"], tz=timezone.utc)
                if creds.get("expiry_time")
                else None
            )

            def _load() -> TokenSnapshot:
                loaded = session.load_oauth_session(
                    creds["token_type"], creds["access_token"], creds["refresh_token"], expiry
                )
                if not loaded:
                    raise RuntimeError("Tidal rejected the stored session")
                return self._session_token_snapshot(session)

            snapshot = await self._run_blocking(_load, timeout=15.0)
            async with self._refresh_lock:
                if self.session is not session:
                    log_provider_failure("Tidal", "session restore", RuntimeError("session replaced"))
                    self.invalidate_login_cache()
                    return
                if snapshot != TokenSnapshot.from_mapping(creds):
                    await self.tokens.replace(snapshot)
                self._login_cache = True
                self._login_cache_time = asyncio.get_running_loop().time()
                log.info("Tidal session loaded successfully")
        except asyncio.TimeoutError:
            log.warning("Timed out loading Tidal session from stored credentials")
            self.invalidate_login_cache()
        except Exception as error:
            log_provider_failure("Tidal", "session restore", error)
            self.invalidate_login_cache()

    async def refresh_tokens(self, *, force: bool = False) -> bool:
        """Refresh expiring credentials, or force renewal after an API rejection."""
        if not self.session:
            return False
        async with self._refresh_lock:
            session = self.session
            if not session:
                return False
            now = asyncio.get_running_loop().time()
            if force and self._last_forced_refresh and now - self._last_forced_refresh < FORCED_REFRESH_GRACE:
                return True
            if not force:
                try:
                    expiry_time = session.expiry_time
                    if expiry_time:
                        expiry_aware = _ensure_aware(expiry_time)
                        if _utc_now() + timedelta(hours=2) <= expiry_aware:
                            return True
                except Exception:
                    pass
            # Do not eagerly poison _login_cache = False before the network call:
            # existing tokens remain valid during routine proactive refreshes.
            log.info("Refreshing Tidal tokens...")
            succeeded = False
            try:
                refresh_method = getattr(session, "token_refresh", None)
                if not callable(refresh_method):
                    log.error("Installed tidalapi session does not expose token refresh support")
                    return False

                def _refresh() -> TokenSnapshot:
                    refresh_token = session.refresh_token
                    if not isinstance(refresh_token, str) or not refresh_token.strip():
                        raise RuntimeError("Tidal session has no refresh token")
                    if not refresh_method(refresh_token):
                        raise RuntimeError("Tidal rejected the token refresh")
                    return self._session_token_snapshot(session)

                with track_optional(self._telemetry, "tidal_api", "token_refresh"):
                    snapshot = await self._run_blocking(_refresh, timeout=15.0)
                if self.session is not session:
                    return False
                replace_task = asyncio.create_task(self.tokens.replace(snapshot))
                try:
                    await asyncio.shield(replace_task)
                except asyncio.CancelledError:
                    replace_task.add_done_callback(discard_task_exception)
                    raise
                self._login_cache = True
                self._login_cache_time = asyncio.get_running_loop().time()
                self._last_forced_refresh = self._login_cache_time
                succeeded = True
                if self._telemetry is not None:
                    self._telemetry.record_event("tidal", "token_refresh", outcome="ok")
                log.info("Tidal tokens refreshed successfully")
                return True
            except Exception as error:
                if self._telemetry is not None:
                    self._telemetry.record_event(
                        "tidal", "token_refresh", outcome="error", detail=type(error).__name__
                    )
                log_provider_failure("Tidal", "token refresh", error)
                return False
            finally:
                if not succeeded:
                    self.invalidate_login_cache()

    def start_refresh_loop(self) -> None:
        if self._refresh_task:
            self._refresh_task.cancel()
        self._refresh_task = asyncio.create_task(self._auto_refresh_tokens())
        self._refresh_task.add_done_callback(discard_task_exception)

    async def unload(self) -> None:
        tasks = set(self._inflight.values())
        if self._refresh_task is not None:
            tasks.add(self._refresh_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._inflight.clear()
        self._refresh_task = None
        self._runner.shutdown()

    async def logout(self) -> None:
        """Atomically clear persisted and in-memory OAuth state."""
        async with self._refresh_lock:
            # Swap session and invalidate login BEFORE any await so in-flight
            # login checks and new requests cannot bind or resurrect the old session.
            tidal_mod = _tp_attr("tidalapi", tidalapi)
            avail = _tp_attr("TIDALAPI_AVAILABLE", TIDALAPI_AVAILABLE)
            self.session = tidal_mod.Session() if avail and tidal_mod is not None else None
            if self.session is not None:
                _harden_session_timeouts(self.session)
            self._login_cache = False
            self._login_cache_time = asyncio.get_running_loop().time()
            self._last_forced_refresh = 0.0
            tasks = list(self._inflight.values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._inflight.clear()
            self._cache.clear()
            await self.tokens.logout()

    @property
    def cached_login_state(self) -> Optional[bool]:
        """Return the last cached authentication state without making network calls."""
        return self._login_cache

    def invalidate_login_cache(self) -> None:
        self._login_cache = None
        self._login_cache_time = 0.0

    async def complete_device_login(
        self,
        session: Any,
        future: Any,
        login_url: Any,
        *,
        is_closing: Callable[[], bool],
    ) -> bool:
        """Await OAuth device login, persist tokens, and start refresh if still current."""
        await self._await_device_login(future, login_url)
        snapshot = await self._run_blocking(
            lambda: self._session_token_snapshot(session), timeout=5.0,
        )
        async with self._refresh_lock:
            if is_closing() or self.session is not session:
                return False
            await self.tokens.replace(snapshot)
            self.invalidate_login_cache()
        self.start_refresh_loop()
        return True

    async def is_logged_in(self) -> bool:
        session = self.session
        if not session:
            return False
        now = asyncio.get_running_loop().time()
        if self._login_cache is not None and (now - self._login_cache_time) < LOGIN_CACHE_TTL:
            return self._login_cache
        try:
            return bool(
                await self._coalesce(
                    "login_check",
                    str(id(session)),
                    lambda: self._check_login_uncached(session),
                )
            )
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if self.session is not session and current is not None and current.cancelling() == 0:
                return False
            raise

    async def _check_login_uncached(self, session: Any) -> bool:
        retries = _tp_attr("LOGIN_CHECK_RETRIES", LOGIN_CHECK_RETRIES)
        for attempt in range(retries):
            if session is not self.session:
                return False
            try:
                result = bool(await self._run_blocking(session.check_login, timeout=LOGIN_CHECK_TIMEOUT))
                if session is not self.session:
                    return False
                self._login_cache = result
                self._login_cache_time = asyncio.get_running_loop().time()
                return result
            except asyncio.TimeoutError:
                if session is not self.session:
                    return False
                log.warning(f"Timed out checking Tidal login (attempt {attempt + 1}/{retries})")
                if attempt < retries - 1:
                    await asyncio.sleep(2)
            except Exception as error:
                if session is not self.session:
                    return False
                log.warning("Could not check the Tidal login state (%s)", type(error).__name__)
                self.invalidate_login_cache()
                return False
        return False

    async def _auto_refresh_tokens(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            sleep_secs = 3600
            try:
                if await self.is_logged_in():
                    expiry_time = self.session.expiry_time
                    if expiry_time:
                        expiry_aware = _ensure_aware(expiry_time)
                        until_expiry = (expiry_aware - _utc_now()).total_seconds()
                        sleep_secs = max(60, until_expiry - 7200)
            except Exception:
                pass
            await asyncio.sleep(sleep_secs)
            try:
                if not await self.is_logged_in():
                    continue
                expiry_time = self.session.expiry_time
                if not expiry_time:
                    continue
                expiry_aware = _ensure_aware(expiry_time)
                if _utc_now() + timedelta(hours=2) <= expiry_aware:
                    continue
                await self.refresh_tokens()
            except Exception as error:
                log_provider_failure("Tidal", "automatic token refresh", error)

    async def search(
        self,
        query: str,
        filter_remixes: bool = False,
        *,
        cache: bool = True,
        background: bool = False,
        cache_category: str = "search",
    ) -> List[Any]:
        api_query = " ".join(str(query or "").split()).strip()
        if not api_query:
            return []
        visible_query = strip_invisible_fillers(api_query).strip()
        if not visible_query:
            return []
        normalized_query = normalize_identity_text(visible_query) or visible_query.casefold()
        cache_key = f"{normalized_query}:{filter_remixes}"
        if not cache:
            if not self.session:
                return []
            return await self._search_uncached(
                api_query,
                filter_remixes,
                cache_key,
                cache=False,
                background=background,
                cache_category=cache_category,
            )
        if not self.session:
            return []
        if cache_category != "search":
            foreground_hit = self._get_cached("search", cache_key, record_miss=False)
            if foreground_hit is not _CACHE_MISS:
                return foreground_hit
        return await self._cached_lookup(
            cache_category,
            cache_key,
            lambda: (
                self._search_uncached(api_query, filter_remixes, cache_key)
                if not background and cache_category == "search"
                else self._search_uncached(
                    api_query,
                    filter_remixes,
                    cache_key,
                    cache=True,
                    background=background,
                    cache_category=cache_category,
                )
            ),
            default=[],
        )

    async def _search_uncached(
        self,
        query: str,
        filter_remixes: bool,
        cache_key: str,
        *,
        cache: bool = True,
        background: bool = False,
        cache_category: str = "search",
    ) -> List[Any]:
        try:
            def run_search():
                if _tp_attr("TIDAL_MODELS_AVAILABLE", TIDAL_MODELS_AVAILABLE) and (
                    track_cls := _tp_attr("TidalTrack", TidalTrack)
                ) is not None:
                    return self.session.search(query, models=[track_cls])
                return self.session.search(query)

            sem = self.bg_semaphore if background else self.api_semaphore
            tag = "rec_search" if cache_category == "rec_search" else "search"
            with track_optional(self._telemetry, "tidal_api", tag):
                result = await self._run_with_backoff(
                    run_search, timeout=10.0, semaphore=sem,
                )
            tracks = self._extract_tracks(result)
            filtered = self._filter_tracks(tracks) if filter_remixes else tracks
            if cache:
                ttl = 600.0 if filtered else (60.0 if cache_category != "search" else 30.0)
                self._set_cached(cache_category, cache_key, filtered[:20], ttl)
            return filtered
        except asyncio.TimeoutError:
            log.warning("Tidal catalog search timed out")
            return []
        except Exception as error:
            log_provider_failure("Tidal", "catalog search", error)
            return []

    async def get_track_by_isrc(self, isrc: str) -> Optional[Any]:
        return await self._cached_lookup(
            "isrc", isrc, lambda: self._get_track_by_isrc_uncached(isrc),
        )

    async def _get_track_by_isrc_uncached(self, isrc: str) -> Optional[Any]:
        try:
            def _fetch():
                if hasattr(self.session, "get_tracks_by_isrc"):
                    results = self.session.get_tracks_by_isrc(isrc)
                    if isinstance(results, (list, tuple)):
                        return results[0] if results else None
                return _CACHE_MISS

            with track_optional(self._telemetry, "tidal_api", "isrc"):
                res = await self._run_with_backoff(_fetch, timeout=10.0, semaphore=self.api_semaphore)
            if res is _CACHE_MISS:
                return None
            self._set_cached("isrc", isrc, res, 3600.0 if res else 30.0)
            return res
        except Exception as error:
            log_provider_failure("Tidal", "ISRC lookup", error)
            return None

    async def get_track(self, track_id: str) -> Optional[Any]:
        return await self._cached_lookup(
            "track", track_id, lambda: self._get_track_uncached(track_id),
        )

    async def _get_track_uncached(self, track_id: str) -> Optional[Any]:
        try:
            with track_optional(self._telemetry, "tidal_api", "track"):
                res = await self._run_with_backoff(
                    lambda: self.session.track(track_id), timeout=10.0, semaphore=self.api_semaphore,
                )
            self._set_cached("track", track_id, res, 3600.0 if res else 30.0)
            return res
        except asyncio.TimeoutError:
            log.warning("Tidal track lookup timed out.")
            return None
        except Exception as error:
            log_provider_failure("Tidal", "track lookup", error)
            return None

    async def get_video(self, video_id: str) -> Optional[Any]:
        if not self.session or not hasattr(self.session, "video"):
            return None
        return await self._cached_lookup(
            "video", video_id, lambda: self._get_video_uncached(video_id),
        )

    async def _get_video_uncached(self, video_id: str) -> Optional[Any]:
        try:
            with track_optional(self._telemetry, "tidal_api", "video"):
                res = await self._run_with_backoff(
                    lambda: self.session.video(video_id), timeout=10.0, semaphore=self.api_semaphore,
                )
            self._set_cached("video", video_id, res, 3600.0 if res else 30.0)
            return res
        except Exception as error:
            log_provider_failure("Tidal", "video lookup", error)
            return None

    async def get_album(self, album_id: str) -> Optional[Any]:
        return await self._cached_lookup(
            "album", album_id, lambda: self._get_album_uncached(album_id),
        )

    async def _get_album_uncached(self, album_id: str) -> Optional[Any]:
        try:
            with track_optional(self._telemetry, "tidal_api", "album"):
                res = await self._run_with_backoff(
                    lambda: self.session.album(album_id), timeout=10.0, semaphore=self.api_semaphore,
                )
            self._set_cached("album", album_id, res, 1800.0 if res else 30.0)
            return res
        except Exception as error:
            log_provider_failure("Tidal", "album lookup", error)
            return None

    async def get_playlist(self, playlist_id: str) -> Optional[Any]:
        return await self._cached_lookup(
            "playlist", playlist_id, lambda: self._get_playlist_uncached(playlist_id),
        )

    async def _get_playlist_uncached(self, playlist_id: str) -> Optional[Any]:
        try:
            with track_optional(self._telemetry, "tidal_api", "playlist"):
                res = await self._run_with_backoff(
                    lambda: self.session.playlist(playlist_id), timeout=10.0, semaphore=self.api_semaphore,
                )
            self._set_cached("playlist", playlist_id, res, 300.0 if res else 30.0)
            return res
        except Exception as error:
            log_provider_failure("Tidal", "playlist lookup", error)
            return None

    async def get_mix(self, mix_id: str) -> Optional[Any]:
        return await self._cached_lookup(
            "mix", mix_id, lambda: self._get_mix_uncached(mix_id),
        )

    async def _get_mix_uncached(self, mix_id: str) -> Optional[Any]:
        res = None
        mix_error: Exception | None = None
        if hasattr(self.session, "mix_v2"):
            try:
                with track_optional(self._telemetry, "tidal_api", "mix"):
                    res = await self._run_with_backoff(
                        lambda: self.session.mix_v2(mix_id), timeout=10.0, semaphore=self.api_semaphore,
                    )
            except Exception as error:
                mix_error = error
        if not res and hasattr(self.session, "mix"):
            try:
                with track_optional(self._telemetry, "tidal_api", "mix"):
                    res = await self._run_with_backoff(
                        lambda: self.session.mix(mix_id), timeout=10.0, semaphore=self.api_semaphore,
                    )
            except Exception as error:
                mix_error = error
        if not res and mix_error is not None:
            log_provider_failure("Tidal", "mix lookup", mix_error)
            return None
        self._set_cached("mix", mix_id, res, 300.0 if res else 30.0)
        return res

    async def get_user_playlists(self) -> List[Any]:
        if not self.session or not hasattr(self.session, "user"):
            return []
        try:
            def _fetch():
                user = self.session.user
                if hasattr(user, "playlists"):
                    val = user.playlists
                    return list(val() if callable(val) else val)
                return []

            return await self._run_with_backoff(_fetch, timeout=15.0, semaphore=self.api_semaphore)
        except Exception as error:
            log_provider_failure("Tidal", "user playlists lookup", error)
            return []

    async def get_user_playlist_by_id(self, playlist_id: str) -> Optional[Any]:
        if not self.session:
            return None
        try:
            pl = await self.get_playlist(playlist_id)
            if pl is None:
                return None
            creator = getattr(pl, "creator", None)
            session_user = getattr(self.session, "user", None)
            if creator is None or session_user is None:
                log.warning("Refusing playlist write: Tidal did not expose playlist ownership metadata")
                return None
            creator_id = getattr(creator, "id", None)
            user_id = getattr(session_user, "id", None)
            if creator_id is None or user_id is None:
                log.warning("Refusing playlist write: Tidal returned incomplete ownership metadata")
                return None
            if str(creator_id) != str(user_id):
                return None
            return pl
        except Exception as error:
            log_provider_failure("Tidal", "playlist ownership lookup", error)
            return None

    async def create_user_playlist(self, name: str, description: str = "") -> Optional[Any]:
        if not self.session or not hasattr(self.session, "user"):
            return None
        try:
            def _create():
                user = self.session.user
                if hasattr(user, "create_playlist"):
                    return user.create_playlist(name, description)
                return None

            return await self._run_with_backoff(_create, timeout=15.0, semaphore=self.api_semaphore)
        except Exception as error:
            log_provider_failure("Tidal", "playlist creation", error)
            return None

    async def add_track_to_playlist(self, playlist: Any, track_id: int) -> bool:
        if not playlist or not hasattr(playlist, "add"):
            return False
        try:
            await self._run_with_backoff(
                lambda: playlist.add([track_id]), timeout=10.0, semaphore=self.api_semaphore,
            )
            if (pl_id := getattr(playlist, "id", None)) is not None:
                bucket = self._cache.get("playlist")
                if bucket is not None:
                    bucket.pop(str(pl_id), None)
            return True
        except Exception as error:
            log_provider_failure("Tidal", "playlist track addition", error)
            return False

    async def remove_track_from_playlist(self, playlist: Any, track_id: int) -> bool:
        if not playlist or not hasattr(playlist, "remove_by_id"):
            return False
        try:
            await self._run_with_backoff(
                lambda: playlist.remove_by_id(track_id), timeout=10.0, semaphore=self.api_semaphore,
            )
            if (pl_id := getattr(playlist, "id", None)) is not None:
                bucket = self._cache.get("playlist")
                if bucket is not None:
                    bucket.pop(str(pl_id), None)
            return True
        except Exception as error:
            log_provider_failure("Tidal", "playlist track removal", error)
            return False

    async def get_items(self, container: Any) -> List[Any]:
        max_items = _tp_attr("MAX_ITEMS", MAX_ITEMS)
        if hasattr(container, "items") and callable(container.items):
            try:
                with track_optional(self._telemetry, "tidal_api", "paginate"):
                    return await self._paginate_items(container)
            except TypeError as error:
                log_provider_failure("Tidal", "paginated item fetch", error)
            except Exception as error:
                log_provider_failure("Tidal", "paginated item fetch", error)
                return []

        def _fetch():
            if hasattr(container, "tracks"):
                val = container.tracks
                return list(islice(val() if callable(val) else val, max_items))
            if hasattr(container, "items"):
                val = container.items
                return list(islice(val() if callable(val) else val, max_items))
            return []

        try:
            items = await self._run_with_backoff(_fetch, timeout=30.0, semaphore=self.api_semaphore)
        except asyncio.TimeoutError:
            log.error("Timed out extracting items from Tidal container")
            return []
        except Exception as error:
            log_provider_failure("Tidal", "item extraction", error)
            return []
        return items[:max_items]

    async def _paginate_items(self, container: Any) -> List[Any]:
        max_items = _tp_attr("MAX_ITEMS", MAX_ITEMS)
        page_limit = _tp_attr("PAGINATION_LIMIT", PAGINATION_LIMIT)
        raw_tracks = getattr(container, "num_tracks", None)
        known_total: Optional[int] = None
        if isinstance(raw_tracks, int) and not isinstance(raw_tracks, bool) and raw_tracks >= 0:
            raw_videos = getattr(container, "num_videos", None)
            if raw_videos is None:
                total_items = raw_tracks
                known_total = total_items if total_items > 0 else None
            elif isinstance(raw_videos, int) and not isinstance(raw_videos, bool) and raw_videos >= 0:
                total_items = raw_tracks + raw_videos
                known_total = total_items if total_items > 0 else None
        target_cap = min(max_items, known_total) if known_total is not None else max_items
        all_items: List[Any] = []
        _sparse_supported: Optional[bool] = None

        def _fetch_page(offset: int, limit: int, sparse: Optional[bool]) -> _PageResult:
            if sparse is False:
                return _PageResult(
                    items=list(islice(container.items(limit=limit, offset=offset), limit)),
                    sparse_supported=None,
                )
            try:
                result = list(
                    islice(container.items(limit=limit, offset=offset, sparse_album=True), limit)
                )
                return _PageResult(items=result, sparse_supported=True)
            except TypeError:
                return _PageResult(
                    items=list(islice(container.items(limit=limit, offset=offset), limit)),
                    sparse_supported=False,
                )

        async def _load_page(offset: int) -> _PageResult:
            limit = min(page_limit, target_cap - offset)
            try:
                return await self._run_with_backoff(
                    lambda o=offset, lim=limit, sp=_sparse_supported: _fetch_page(o, lim, sp),
                    timeout=25.0,
                    semaphore=self.api_semaphore,
                )
            except asyncio.TimeoutError:
                log.error(f"Pagination timeout at offset {offset}")
                raise
            except TypeError:
                raise
            except Exception as error:
                log_provider_failure("Tidal", f"pagination at offset {offset}", error)
                raise

        first_page = await _load_page(0)
        if _sparse_supported is None and first_page.sparse_supported is not None:
            _sparse_supported = first_page.sparse_supported
        if not first_page.items:
            return []
        all_items.extend(first_page.items)

        if known_total is not None:
            offsets = list(range(page_limit, target_cap, page_limit))
            for start in range(0, len(offsets), 2):
                batch_offsets = offsets[start:start + 2]
                try:
                    async with asyncio.TaskGroup() as tg:
                        tasks = [tg.create_task(_load_page(o)) for o in batch_offsets]
                    pages = [task.result() for task in tasks]
                except ExceptionGroup as group:
                    raise group.exceptions[0] from None
                stop = False
                for page in pages:
                    if not page.items:
                        stop = True
                        break
                    all_items.extend(page.items)
                if stop:
                    break
            return all_items[:max_items]

        offset = page_limit
        while len(all_items) < max_items:
            page = await _load_page(offset)
            if not page.items:
                break
            all_items.extend(page.items)
            offset += page_limit
        return all_items[:max_items]

    def _extract_tracks(self, result: Any) -> List[Any]:
        def _page_items(value: Any) -> List[Any]:
            items = getattr(value, "items", None)
            return items if isinstance(items, list) else []

        if (t := getattr(result, "tracks", None)) is not None:
            return t if isinstance(t, list) else _page_items(t)
        if isinstance(result, dict):
            t = result.get("tracks", [])
            return t if isinstance(t, list) else _page_items(t)
        return result if isinstance(result, list) else []

    def _filter_tracks(self, tracks: List[Any]) -> List[Any]:
        if not tracks:
            return []

        def haystack(track: Any) -> str:
            name = getattr(track, "name", "") or ""
            full_name = getattr(track, "full_name", "") or ""
            return f"{name} {full_name}" if full_name else name

        return [t for t in tracks if not FILTER_REGEX.search(haystack(t))]
