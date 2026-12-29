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
