"""Spotify OAuth, client lifecycle, token rotation, and playlist/album paging."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from ..playback.telemetry import track_optional
from .tidal_handler import log_provider_failure as _log_provider_failure

log = logging.getLogger("red.tidalplayerexp")

SPOTIFY_REDIRECT_URI = "http://127.0.0.1:2402/callback"
SPOTIFY_OAUTH_SCOPE = "playlist-read-private playlist-read-collaborative"


def secret_digest(value: object) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def spotify_fingerprint(tokens: Mapping[str, str]) -> tuple[str, str, str]:
    """Identify an applied token set via SHA-256 digests (no raw secrets)."""
    return (
        secret_digest(tokens.get("client_id")),
        secret_digest(tokens.get("client_secret")),
        secret_digest(tokens.get("refresh_token")),
    )


class SpotifyProvider:
    """Owns Spotify client state, OAuth login flow, rotation persistence, and paging."""

    __slots__ = (
        "bot",
        "_run_blocking",
        "_is_closing",
        "_retry_cooldown",
        "_max_items",
        "_login_ttl",
        "_login_error_cls",
        "_get_runtime",
        "_telemetry",
        "client",
        "auth_manager",
        "refresh_token",
        "fingerprint",
        "retry_after",
        "login_states",
        "login_views",
        "commit_lock",
        "pending_token_info",
    )

    def __init__(
        self,
        bot: Any,
        *,
        run_blocking: Callable[..., Awaitable[Any]],
        is_closing: Callable[[], bool],
        retry_cooldown: float,
        max_items: int,
        login_ttl: float,
        login_error_cls: type[Exception],
        get_runtime: Callable[[], dict[str, Any]],
        telemetry: Any = None,
    ) -> None:
        self.bot = bot
        self._run_blocking = run_blocking
        self._is_closing = is_closing
        self._retry_cooldown = retry_cooldown
        self._max_items = max_items
        self._login_ttl = login_ttl
        self._login_error_cls = login_error_cls
        self._get_runtime = get_runtime
        self._telemetry = telemetry
        self.client: Any | None = None
        self.auth_manager: Any | None = None
        self.refresh_token: str | None = None
        self.fingerprint: tuple[str, str, str] | None = None
        self.retry_after: float = 0.0
        self.login_states: dict[int, tuple[str, float]] = {}
        self.login_views: dict[int, Any] = {}
        self.commit_lock = asyncio.Lock()
        self.pending_token_info: dict[str, Any] | None = None

    def reset(self) -> None:
        """Clear client references and stop any pending OAuth login views."""
        self.client = None
        self.auth_manager = None
        self.refresh_token = None
        self.fingerprint = None
        self.retry_after = 0.0
        self.login_states.clear()
        for view in self.login_views.values():
            view.stop()
        self.login_views.clear()

    def apply(
        self,
        client: Any | None,
        manager: Any | None,
        refresh_token: str | None,
        fingerprint: tuple[str, str, str],
    ) -> None:
        """Swap the Spotify client in one assignment each; never mid-build."""
        self.client = client
        self.auth_manager = manager
        self.refresh_token = refresh_token
        self.fingerprint = fingerprint

    def parse_callback(self, callback_url: str, expected_state: str) -> str:
        err_cls = self._login_error_cls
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
            raise err_cls("Invalid Spotify redirect URL.") from None
        if not is_expected_redirect:
            raise err_cls("Invalid Spotify redirect URL.")

        query = parse_qs(parsed.query, keep_blank_values=True)
        if query.get("error"):
            raise err_cls("Spotify authorization was denied.")
        states = query.get("state", [])
        if len(states) != 1 or not secrets.compare_digest(states[0], expected_state):
            raise err_cls("Invalid Spotify OAuth state.")
        codes = query.get("code", [])
        if len(codes) != 1 or not codes[0]:
            raise err_cls("Spotify callback did not include an authorization code.")
        return codes[0]

    def new_oauth(
        self,
        client_id: str,
        client_secret: str,
        *,
        state: Optional[str] = None,
        token_info: Optional[dict[str, Any]] = None,
    ) -> Any:
        rt = self._get_runtime()
        return rt["SpotifyOAuth"](
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=SPOTIFY_REDIRECT_URI,
            state=state,
            scope=SPOTIFY_OAUTH_SCOPE,
            open_browser=False,
            requests_timeout=15.0,
            cache_handler=rt["MemoryCacheHandler"](token_info=token_info),
        )

    async def initialize(
        self,
        *,
        tokens: Mapping[str, str] | None = None,
        retry_if_missing: bool = False,
        init_locked: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        async with self.commit_lock:
            if tokens is not None and self.client is not None and (
                self.fingerprint == spotify_fingerprint(tokens)
                or self.fingerprint == (
                    str(tokens.get("client_id") or ""),
                    str(tokens.get("client_secret") or ""),
                    str(tokens.get("refresh_token") or ""),
                )
            ):
                return
            if retry_if_missing:
                if self.client is not None or self._is_closing():
                    return
                now = asyncio.get_running_loop().time()
                if now < self.retry_after:
                    return
                self.retry_after = now + self._retry_cooldown
            if init_locked is not None:
                await init_locked()
            else:
                await self.initialize_locked()
            if retry_if_missing and self.client is not None:
                self.retry_after = 0.0

    async def initialize_locked(
        self,
        *,
        oauth_factory: Callable[..., Any] | None = None,
    ) -> None:
        """Build a fresh client, then swap it in; readers never see a half state."""
        rt = self._get_runtime()
        initial_token_info = self.pending_token_info
        if not rt["available"]:
            self.apply(None, None, None, spotify_fingerprint({}))
            return
        tokens = await self.bot.get_shared_api_tokens("spotify")
        cid = tokens.get("client_id")
        csec = tokens.get("client_secret")
        if not cid or not csec:
            self.apply(None, None, None, spotify_fingerprint({}))
            return
        make_oauth = oauth_factory or self.new_oauth
        spotipy_mod = rt["spotipy"]
        creds_cls = rt["SpotifyClientCredentials"]
        memory_cache = rt["MemoryCacheHandler"]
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
                oauth = make_oauth(cid, csec, token_info=initial_token_info)
                client = await self._run_blocking(
                    lambda: spotipy_mod.Spotify(auth_manager=oauth, requests_timeout=15.0),
                    timeout=15.0,
                )
                refresh_token = str(initial_token_info["refresh_token"])
            except Exception as error:
                _log_provider_failure("Spotify", "OAuth session activate", error)
                client = None
                oauth = None
                refresh_token = None
        elif stored_refresh_token:
            try:
                token_info = {
                    "access_token": "",
                    "refresh_token": stored_refresh_token,
                    "expires_at": 0,
                    "scope": SPOTIFY_OAUTH_SCOPE,
                }
                oauth = make_oauth(cid, csec, token_info=token_info)
                validated = await self._run_blocking(
                    lambda: oauth.validate_token(token_info),
                    timeout=15.0,
                )
                if isinstance(validated, dict) and validated.get("refresh_token"):
                    client = await self._run_blocking(
                        lambda: spotipy_mod.Spotify(auth_manager=oauth, requests_timeout=15.0),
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
                client = await self._run_blocking(
                    lambda: spotipy_mod.Spotify(
                        client_credentials_manager=creds_cls(
                            cid, csec, cache_handler=memory_cache(),
                        ),
                        requests_timeout=15.0,
                    ),
                    timeout=15.0,
                )
            except Exception as error:
                _log_provider_failure("Spotify", "client initialization", error)
                client = None
        if self._is_closing():
            return
        applied_token = refresh_token if refresh_token is not None else str(stored_refresh_token or "")
        self.apply(
            client, oauth, refresh_token,
            spotify_fingerprint({
                "client_id": cid, "client_secret": csec, "refresh_token": applied_token,
            }),
        )

    async def is_ready(
        self, *, initialize_fn: Callable[..., Awaitable[None]] | None = None,
    ) -> bool:
        if self.client is not None:
            return True
        if initialize_fn is not None:
            await initialize_fn(retry_if_missing=True)
        else:
            await self.initialize(retry_if_missing=True)
        return self.client is not None

    async def begin_login(
        self,
        owner_id: int,
        *,
        oauth_factory: Callable[..., Any] | None = None,
    ) -> tuple[str, str]:
        err_cls = self._login_error_cls
        tokens = await self.bot.get_shared_api_tokens("spotify")
        client_id = tokens.get("client_id")
        client_secret = tokens.get("client_secret")
        if not client_id or not client_secret:
            raise err_cls("Spotify client credentials are not configured.")
        state = secrets.token_urlsafe(32)
        expires_at = asyncio.get_running_loop().time() + self._login_ttl
        make_oauth = oauth_factory or self.new_oauth
        oauth = make_oauth(client_id, client_secret, state=state)
        self.login_states[owner_id] = (state, expires_at)
        return oauth.get_authorize_url(), state

    async def complete_login(
        self,
        owner_id: int,
        callback_url: str,
        *,
        oauth_factory: Callable[..., Any] | None = None,
        init_locked: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        err_cls = self._login_error_cls
        pending = self.login_states.get(owner_id)
        if pending is None:
            raise err_cls("No Spotify login is pending.")
        state, expires_at = pending
        if asyncio.get_running_loop().time() >= expires_at:
            self.clear_login(owner_id)
            raise err_cls("Spotify login expired. Start it again.")

        code = self.parse_callback(callback_url, state)
        tokens = await self.bot.get_shared_api_tokens("spotify")
        client_id = tokens.get("client_id")
        client_secret = tokens.get("client_secret")
        if not client_id or not client_secret:
            raise err_cls("Spotify client credentials are not configured.")

        make_oauth = oauth_factory or self.new_oauth
        oauth = make_oauth(client_id, client_secret, state=state)
        token_info = await self._run_blocking(
            lambda: oauth.get_access_token(code, as_dict=True, check_cache=False),
            timeout=20.0,
        )
        if not isinstance(token_info, dict) or not token_info.get("refresh_token"):
            raise err_cls("Spotify did not return a refreshable token.")

        async with self.commit_lock:
            if self._is_closing() or self.login_states.get(owner_id) != pending:
                raise err_cls("Spotify login is no longer pending. Start it again.")
            if asyncio.get_running_loop().time() >= expires_at:
                self.clear_login(owner_id)
                raise err_cls("Spotify login expired. Start it again.")

            self.clear_login(owner_id)
            await self.bot.set_shared_api_tokens(
                "spotify",
                refresh_token=str(token_info["refresh_token"]),
            )
            self.pending_token_info = token_info
            try:
                if init_locked is not None:
                    await init_locked()
                else:
                    await self.initialize_locked(oauth_factory=oauth_factory)
            finally:
                self.pending_token_info = None
            if self.auth_manager is None or self.client is None:
                raise RuntimeError("Spotify session could not activate after authorization.")

    def is_login_active(self, owner_id: int, view: Any, state: str) -> bool:
        pending = self.login_states.get(owner_id)
        return (
            self.login_views.get(owner_id) is view
            and pending is not None
            and pending[0] == state
        )

    def expire_login(self, owner_id: int, view: Any, state: str) -> None:
        if self.login_views.get(owner_id) is view:
            self.login_views.pop(owner_id, None)
            pending = self.login_states.get(owner_id)
            if pending is not None and pending[0] == state:
                self.login_states.pop(owner_id, None)

    def clear_login(self, owner_id: int) -> None:
        self.login_states.pop(owner_id, None)
        view = self.login_views.pop(owner_id, None)
        if view is not None:
            view.stop()

    async def run(
        self,
        operation: Callable[[Any], Any],
        *,
        timeout: float,
        initialize_fn: Callable[..., Awaitable[None]] | None = None,
    ) -> Any:
        client = self.client
        oauth = self.auth_manager
        if client is None:
            if initialize_fn is not None:
                await initialize_fn(retry_if_missing=True)
            else:
                await self.initialize(retry_if_missing=True)
            client = self.client
            oauth = self.auth_manager
        if client is None:
            raise RuntimeError("Spotify client is unavailable")
        with track_optional(self._telemetry, "spotify_api", "call"):
            result = await self._run_blocking(
                lambda: operation(client),
                timeout=timeout,
            )

        if oauth is not None:
            try:
                cached_token = oauth.cache_handler.get_cached_token()
                if (
                    isinstance(cached_token, dict)
                    and cached_token.get("refresh_token")
                    and str(cached_token["refresh_token"]) != self.refresh_token
                ):
                    async with self.commit_lock:
                        if self._is_closing() or self.client is not client or self.auth_manager is not oauth:
                            return result
                        token_info = oauth.cache_handler.get_cached_token()
                        if isinstance(token_info, dict) and token_info.get("refresh_token"):
                            refresh_token = str(token_info["refresh_token"])
                            if refresh_token != self.refresh_token:
                                await self.bot.set_shared_api_tokens(
                                    "spotify",
                                    refresh_token=refresh_token,
                                )
                                self.refresh_token = refresh_token
                                if self.fingerprint is not None:
                                    self.fingerprint = (
                                        self.fingerprint[0],
                                        self.fingerprint[1],
                                        secret_digest(refresh_token),
                                    )
            except Exception as error:
                _log_provider_failure("Spotify", "token persistence", error)
        return result

    async def fetch_playlist_tracks(
        self,
        playlist_id: str,
        *,
        cancel: asyncio.Event | None = None,
        runner: Callable[..., Awaitable[Any]] | None = None,
    ) -> list[Any]:
        run_op = runner or self.run
        all_items: list[Any] = []
        seen_next: set[str] = set()
        fields = "items(item(name,artists(name),external_ids,duration_ms)),next,total"
        if self._is_closing() or (cancel is not None and cancel.is_set()):
            return []
        with track_optional(self._telemetry, "spotify_api", "playlist"):
            first = await run_op(
                lambda client: client.playlist_items(playlist_id, limit=100, offset=0, fields=fields),
                timeout=20.0,
            )
            if not isinstance(first, dict):
                return []
            page = first.get("items")
            if not isinstance(page, list) or not page:
                return []
            all_items.extend(
                item for item in page
                if isinstance(item, dict) and (item.get("item") or item.get("track"))
            )
            next_url = first.get("next")
            if not isinstance(next_url, str) or not next_url:
                return all_items[:self._max_items]
            total = first.get("total")
            if isinstance(total, int) and not isinstance(total, bool) and total > len(page):
                offsets = list(range(len(page), min(total, self._max_items), 100))
                for start in range(0, len(offsets), 2):
                    if self._is_closing() or (cancel is not None and cancel.is_set()):
                        break
                    batch_offsets = offsets[start:start + 2]
                    try:
                        async with asyncio.TaskGroup() as tg:
                            tasks = [
                                tg.create_task(run_op(
                                    lambda client, o=off: client.playlist_items(
                                        playlist_id, limit=100, offset=o, fields=fields,
                                    ),
                                    timeout=20.0,
                                ))
                                for off in batch_offsets
                            ]
                        pages = [task.result() for task in tasks]
                    except ExceptionGroup as group:
                        raise group.exceptions[0] from None
                    for resp in pages:
                        if not isinstance(resp, dict):
                            continue
                        items = resp.get("items")
                        if not isinstance(items, list):
                            continue
                        all_items.extend(
                            item for item in items
                            if isinstance(item, dict) and (item.get("item") or item.get("track"))
                        )
                return all_items[:self._max_items]
            seen_next.add(next_url)
            offset = len(page)
            while offset < self._max_items:
                if self._is_closing() or (cancel is not None and cancel.is_set()):
                    break
                resp = await run_op(
                    lambda client, o=offset: client.playlist_items(
                        playlist_id, limit=100, offset=o, fields=fields,
                    ),
                    timeout=20.0,
                )
                if not isinstance(resp, dict):
                    break
                page = resp.get("items")
                if not isinstance(page, list) or not page:
                    break
                all_items.extend(
                    item for item in page
                    if isinstance(item, dict) and (item.get("item") or item.get("track"))
                )
                next_url = resp.get("next")
                if not isinstance(next_url, str) or not next_url or next_url in seen_next:
                    break
                seen_next.add(next_url)
                offset += len(page)
            return all_items[:self._max_items]

    async def fetch_album_tracks(
        self,
        album_id: str,
        album_meta: dict[str, Any] | None = None,
        *,
        cancel: asyncio.Event | None = None,
        runner: Callable[..., Awaitable[Any]] | None = None,
    ) -> tuple[list[Any], str]:
        run_op = runner or self.run
        all_items: list[Any] = []
        album_name = album_id
        try:
            with track_optional(self._telemetry, "spotify_api", "album"):
                alb = album_meta if album_meta is not None else await run_op(
                    lambda client: client.album(album_id),
                    timeout=15.0,
                )
                if not isinstance(alb, dict):
                    return [], album_name
                album_name = alb.get("name") or album_id
                tracks = alb.get("tracks", {})
                if not isinstance(tracks, dict):
                    return [], album_name
                page = tracks.get("items")
                if not isinstance(page, list):
                    return [], album_name
                all_items.extend(item for item in page if isinstance(item, dict))
                resp = tracks
                next_url = resp.get("next")
                seen_next_urls: set[str] = set()
                while (
                    isinstance(next_url, str)
                    and next_url
                    and next_url not in seen_next_urls
                    and len(all_items) < self._max_items
                ):
                    if self._is_closing() or (cancel is not None and cancel.is_set()):
                        break
                    seen_next_urls.add(next_url)
                    resp = await run_op(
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
            _log_provider_failure("Spotify", "album fetch", error)
            raise
        if len(all_items) > self._max_items:
            log.warning("Spotify album %s exceeds %s tracks; truncating import.", album_id, self._max_items)
        return all_items[:self._max_items], album_name
