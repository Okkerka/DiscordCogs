"""Async YouTube Data API v3 and oEmbed client over a shared aiohttp session."""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

from .youtube_resolver import _safe_display

YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
YOUTUBE_OEMBED_URL = "https://www.youtube.com/oembed"
_API_TIMEOUT = 15.0
_OEMBED_TIMEOUT = 5.0


class _YouTubeAPIStatusError(RuntimeError):
    """Internal non-secret HTTP/JSON status error safe to propagate."""


class YouTubeDataClient:
    """Lightweight keep-alive YouTube Data API v3 client (replaces googleapiclient)."""

    __slots__ = ("_api_key", "_session", "_owns_session")

    def __init__(
        self,
        api_key: str,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("YouTube API key is required")
        self._api_key = api_key.strip()
        self._session = session
        self._owns_session = False

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        return self._session

    async def _get_json(self, url: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        session = self._get_session()
        try:
            async with asyncio.timeout(timeout):
                async with session.get(url, params=params) as response:
                    if response.status != 200:
                        raise _YouTubeAPIStatusError(f"YouTube API HTTP {response.status}")
                    payload = await response.json(content_type=None)
        except asyncio.CancelledError:
            raise
        except _YouTubeAPIStatusError:
            raise
        except Exception:  # noqa: BLE001 - never leak API key in URL/exception context
            raise RuntimeError("YouTube Data API request failed") from None
        if not isinstance(payload, dict):
            raise RuntimeError("YouTube Data API returned invalid JSON")
        return payload

    async def fetch_video(self, video_id: str) -> dict[str, Any]:
        return await self._get_json(
            f"{YOUTUBE_API_BASE}/videos",
            {"part": "snippet,contentDetails", "id": video_id, "maxResults": 1, "key": self._api_key},
            _API_TIMEOUT,
        )

    async def fetch_playlist_items(
        self, playlist_id: str, *, page_token: str | None = None, max_results: int = 50,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "part": "snippet",
            "playlistId": playlist_id,
            "maxResults": max_results,
            "key": self._api_key,
        }
        if page_token:
            params["pageToken"] = page_token
        return await self._get_json(f"{YOUTUBE_API_BASE}/playlistItems", params, _API_TIMEOUT)

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._owns_session = False


async def fetch_youtube_oembed(
    video_id: str, *, session: aiohttp.ClientSession | None = None,
) -> tuple[str, str | None, str | None] | None:
    """Fast keyless metadata fallback (~100ms, no Deno/yt-dlp spawn)."""
    owns = False
    if session is None or session.closed:
        session = aiohttp.ClientSession()
        owns = True
    try:
        async with asyncio.timeout(_OEMBED_TIMEOUT):
            async with session.get(
                YOUTUBE_OEMBED_URL,
                params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
            ) as response:
                if response.status != 200:
                    return None
                data = await response.json(content_type=None)
        if not isinstance(data, dict):
            return None
        raw_title = data.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            return None
        try:
            title = _safe_display(raw_title, 200)
        except ValueError:
            title = "YouTube video"
        raw_author = data.get("author_name")
        if isinstance(raw_author, str) and raw_author.strip():
            try:
                author: str | None = _safe_display(raw_author, 100)
            except ValueError:
                author = None
        else:
            author = None
        thumb = data.get("thumbnail_url")
        return (
            title,
            author,
            thumb if isinstance(thumb, str) and thumb else None,
        )
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - optional fast path falls back to yt-dlp
        return None
    finally:
        if owns and not session.closed:
            await session.close()


class YouTubeCatalog:
    """Owns YouTube Data API client lifecycle, metadata fallback, and playlist paging."""

    __slots__ = (
        "bot",
        "_get_http_session",
        "_run_ext_blocking",
        "_run_tidal_blocking",
        "_is_closing",
        "_retry_cooldown",
        "_max_items",
        "_get_api_available",
        "_get_client_cls",
        "client",
        "retry_after",
        "key_fingerprint",
        "build_lock",
        "_telemetry",
    )

    def __init__(
        self,
        bot: Any,
        *,
        get_http_session: Any,
        run_ext_blocking: Any,
        run_tidal_blocking: Any,
        is_closing: Any,
        retry_cooldown: float,
        max_items: int,
        get_api_available: Any,
        get_client_cls: Any,
        telemetry: Any = None,
    ) -> None:
        self.bot = bot
        self._get_http_session = get_http_session
        self._run_ext_blocking = run_ext_blocking
        self._run_tidal_blocking = run_tidal_blocking
        self._is_closing = is_closing
        self._retry_cooldown = retry_cooldown
        self._max_items = max_items
        self._get_api_available = get_api_available
        self._get_client_cls = get_client_cls
        self.client: Any | None = None
        self.retry_after: float = 0.0
        self.key_fingerprint: str | None = None
        self.build_lock = asyncio.Lock()
        self._telemetry = telemetry

    def reset(self) -> None:
        self.client = None
        self.key_fingerprint = None
        self.retry_after = 0.0

    async def close(self) -> None:
        from .tidal_handler import log_provider_failure as _log_provider_failure

        client_cls = self._get_client_cls()
        if isinstance(client_cls, type) and isinstance(self.client, client_cls):
            try:
                await self.client.close()
            except Exception as error:
                _log_provider_failure("YouTube", "session close", error)

    async def initialize(self, *, retry_if_missing: bool = False) -> None:
        from .spotify import secret_digest
        from .tidal_handler import log_provider_failure as _log_provider_failure

        async with self.build_lock:
            if retry_if_missing:
                if self.client is not None or self._is_closing():
                    return
                now = asyncio.get_running_loop().time()
                if now < self.retry_after:
                    return
                self.retry_after = now + self._retry_cooldown
            tokens = await self.bot.get_shared_api_tokens("youtube")
            key = tokens.get("api_key")
            fingerprint = f"key:{secret_digest(key)}"
            if self.client is not None and fingerprint == self.key_fingerprint:
                return
            client_cls = self._get_client_cls()
            client: Any | None = None
            if self._get_api_available() and key:
                try:
                    client = client_cls(key, session=self._get_http_session())
                except Exception as error:
                    _log_provider_failure("YouTube", "client initialization", error)
            if self._is_closing():
                if isinstance(client_cls, type) and isinstance(client, client_cls):
                    await client.close()
                return
            previous = self.client
            self.client = client
            if isinstance(client_cls, type) and isinstance(previous, client_cls) and previous is not client:
                await previous.close()
            self.key_fingerprint = fingerprint
            if retry_if_missing and client is not None:
                self.retry_after = 0.0

    async def is_ready(self, *, initialize_fn: Any = None) -> bool:
        if self.client is not None:
            return True
        if initialize_fn is not None:
            await initialize_fn(retry_if_missing=True)
        else:
            await self.initialize(retry_if_missing=True)
        return self.client is not None

    @staticmethod
    def snippet_metadata(
        video_id: str, snippet: Any, *, duration: int | None = None,
    ) -> Any:
        from ..domain.normalization import YOUTUBE_SKIP_TITLES
        from .youtube_resolver import YouTubeVideoMetadata

        if not isinstance(snippet, dict) or not isinstance(snippet.get("title"), str):
            raise ValueError("Invalid video metadata")
        raw_title = snippet["title"].strip()
        if not raw_title:
            raise ValueError("Unavailable video")
        try:
            title = _safe_display(raw_title, 200)
        except ValueError:
            title = "YouTube video"
        if title.casefold() in YOUTUBE_SKIP_TITLES:
            raise ValueError("Unavailable video")
        channel = snippet.get("videoOwnerChannelTitle") or snippet.get("channelTitle")
        if channel is not None and not isinstance(channel, str):
            raise ValueError("Invalid video metadata")
        if channel is not None:
            try:
                channel = _safe_display(channel, 100)
            except ValueError:
                channel = None
        thumbnail = None
        thumbnails = snippet.get("thumbnails")
        if isinstance(thumbnails, dict):
            for quality in ("maxres", "standard", "high", "medium", "default"):
                value = thumbnails.get(quality)
                if isinstance(value, dict) and isinstance(value.get("url"), str):
                    thumbnail = value["url"]
                    break
        return YouTubeVideoMetadata(video_id, title, channel, duration, thumbnail)

    async def fetch_video_metadata(
        self,
        video_id: str,
        *,
        youtube_resolver: Any,
        ready_fn: Any,
        snippet_fn: Any = None,
    ) -> Any:
        from ..domain.normalization import YOUTUBE_SKIP_TITLES
        from ..playback.models import SourceKind, SourceReference
        from ..playback.telemetry import track_optional
        from .tidal_handler import log_provider_failure as _log_provider_failure
        from .youtube_resolver import YouTubeResolver, YouTubeVideoMetadata, parse_youtube_api_duration

        reference = SourceReference(SourceKind.YOUTUBE, video_id)
        to_meta = snippet_fn or self.snippet_metadata
        client_cls = self._get_client_cls()
        if await ready_fn():
            try:
                with track_optional(self._telemetry, "youtube_metadata", "api"):
                    if isinstance(self.client, client_cls):
                        response = await self.client.fetch_video(video_id)
                    else:
                        response = await self._run_tidal_blocking(
                            self.client.videos().list(part="snippet,contentDetails", id=video_id, maxResults=1).execute,
                            timeout=15.0,
                        )
                item = response["items"][0]
                return to_meta(
                    video_id, item["snippet"],
                    duration=parse_youtube_api_duration(item.get("contentDetails", {}).get("duration")),
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                _log_provider_failure("YouTube", "metadata API", error)
        if getattr(youtube_resolver.fetch_metadata, "__func__", None) is YouTubeResolver.fetch_metadata:
            with track_optional(self._telemetry, "youtube_metadata", "oembed"):
                oembed = await fetch_youtube_oembed(video_id, session=self._get_http_session())
            if oembed is not None:
                title, author, thumb = oembed
                if title.casefold() in YOUTUBE_SKIP_TITLES:
                    raise ValueError("Unavailable video")
                return YouTubeVideoMetadata(video_id, title, author, None, thumb)
        with track_optional(self._telemetry, "youtube_metadata", "yt_dlp"):
            metadata = await youtube_resolver.fetch_metadata(reference)
        if metadata.title.casefold() in YOUTUBE_SKIP_TITLES:
            raise ValueError("Unavailable video")
        return metadata

    async def fetch_playlist_items(
        self, playlist_id: str, *, cancel: asyncio.Event | None = None,
    ) -> tuple[list[Any], bool]:
        import logging

        from ..domain.normalization import YOUTUBE_SKIP_TITLES

        log = logging.getLogger("red.tidalplayerexp")
        all_items: list[Any] = []
        page_token: str | None = None
        seen_page_tokens: set[str] = set()
        raw_count = 0
        truncated = False
        client_cls = self._get_client_cls()
        while raw_count < self._max_items:
            if self._is_closing() or (cancel is not None and cancel.is_set()):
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
            if isinstance(self.client, client_cls):
                resp = await self.client.fetch_playlist_items(
                    playlist_id, page_token=page_token, max_results=50,
                )
            else:
                kwargs: dict[str, Any] = {"part": "snippet", "playlistId": playlist_id, "maxResults": 50}
                if page_token:
                    kwargs["pageToken"] = page_token
                resp = await self._run_ext_blocking(
                    self.client.playlistItems().list(**kwargs).execute, timeout=20.0,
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
            remaining = self._max_items - raw_count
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
            if raw_count >= self._max_items:
                truncated = True
                break
            page_token = next_page_token
        return all_items[:self._max_items], truncated
