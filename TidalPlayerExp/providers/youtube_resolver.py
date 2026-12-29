"""Bounded, child-process YouTube extraction with no in-process yt-dlp import."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import math
import os
import re
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from ..domain.identity import strip_invisible_fillers
from ..domain.media_hosts import has_control_char, validate_media_url
from ..domain.models import TrackMeta
from ..domain.normalization import clamp_text
from ..playback import ResolvedSource, SourceKind, SourceReference
from ..playback.errors import PlaybackUnavailable, SourceResolutionError
from .extractor_worker import (
    _CLOSE_DEADLINE,
    _CLOSE_TOTAL_DEADLINE,
    _GRACE_PERIOD,
    _REAP_ATTEMPTS,
    MIN_YT_DLP_VERSION as _MIN_YT_DLP_VERSION,
    ProcessFactory,
    SubprocessExtractorWorker,
    _deno_path,
    _signal_process_group,
    _validated_deno,
    _validated_dependency_root,
    _yt_dlp_installation,
    _yt_dlp_root,
)

_VIDEO_ID_LENGTH = 11
_MAX_TITLE = 200
_MAX_CHANNEL = 100
_MAX_THUMBNAIL = 2048
_MAX_STDOUT = 16 * 1024
_MAX_PLAYLIST_LIMIT = 100
_VIDEO_DEADLINE = 30.0
_MAX_START_DELAY = 60.0
_PLAYLIST_DEADLINE = 45.0
_ALLOWED_HEADERS = {"user-agent": "User-Agent", "referer": "Referer", "origin": "Origin"}
_API_DURATION = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?\Z", re.ASCII)
YOUTUBE_METADATA_TEMPLATE = (
    '{"id":%(id)j,"title":%(title)j,"uploader":%(uploader)j,"channel":%(channel)j,'
    '"duration":%(duration)j,"thumbnail":%(thumbnail)j,"availability":%(availability)j,'
    '"has_drm":%(has_drm)j}'
)
_METADATA_TEMPLATE = YOUTUBE_METADATA_TEMPLATE
_YOUTUBE_MEDIA_DOMAINS: Final = (
    "googlevideo.com",
    "youtube.com",
    "youtube-nocookie.com",
    "ytimg.com",
)


def _safe_display(value: object, limit: int) -> str:
    raw = str(value or "")
    text = raw if raw.isascii() else unicodedata.normalize("NFKC", strip_invisible_fillers(raw))
    if not text.isascii():
        text = strip_invisible_fillers(text)
    # Strip invisible/format (Cf) and replace control (Cc) characters with spaces.
    chars: list[str] = []
    for char in text:
        if 32 <= ord(char) < 127:
            chars.append(char)
            continue
        cat = unicodedata.category(char)
        if cat == "Cc":
            chars.append(" ")
        elif cat != "Cf":
            chars.append(char)
    cleaned = " ".join("".join(chars).split()).strip()
    if not cleaned:
        raise ValueError
    return clamp_text(cleaned, limit)


def _valid_https_url(value: object, *, limit: int | None = None) -> str:
    return validate_media_url(value, limit=limit, allow_loopback=False, strict_port=True)


def _valid_media_url(value: object) -> str:
    url = _valid_https_url(value)
    host = (urlsplit(url).hostname or "").lower().removesuffix(".")
    if not any(host == domain or host.endswith(f".{domain}") for domain in _YOUTUBE_MEDIA_DOMAINS):
        raise ValueError
    return url


def _positive_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError
    return value


def normalize_duration_seconds(value: object) -> int | None:
    """Normalize extractor seconds without treating live/unknown zero as failure."""
    if value is None or value == "NA":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError
    try:
        finite = math.isfinite(value)
    except OverflowError:
        raise ValueError from None
    if not finite:
        raise ValueError
    return max(1, int(value)) if value else None


_duration_seconds = normalize_duration_seconds


def _start_delay(value: object) -> float:
    """Return the bounded wait before an extracted media URL becomes fetchable."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        if not math.isfinite(value):
            return 0.0
        raw_delay = float(value) - time.time()
    except OverflowError:
        return 0.0
    return min(max(0.0, raw_delay), _MAX_START_DELAY)


def parse_youtube_api_duration(value: object) -> int | None:
    """Read YouTube contentDetails.duration (ISO 8601 days/hours/minutes/seconds)."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError
    match = _API_DURATION.fullmatch(value)
    if match is None or not any(match.groups()) or value.endswith("T"):
        raise ValueError
    seconds = sum(int(part or 0) * scale for part, scale in zip(match.groups(), (86400, 3600, 60, 1)))
    return seconds or None


@dataclass(frozen=True, slots=True)
class YouTubeVideoMetadata:
    """Safe display metadata; playback URLs and headers are intentionally absent."""

    video_id: str
    title: str
    channel: str | None
    duration: int | None
    thumbnail: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.video_id, str) or len(self.video_id) != _VIDEO_ID_LENGTH:
            raise ValueError
        if any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for char in self.video_id):
            raise ValueError
        object.__setattr__(self, "title", _safe_display(self.title, _MAX_TITLE))
        if self.channel is not None:
            object.__setattr__(self, "channel", _safe_display(self.channel, _MAX_CHANNEL))
        object.__setattr__(self, "duration", normalize_duration_seconds(self.duration))
        if self.thumbnail is not None:
            try:
                safe_thumb = _valid_https_url(self.thumbnail, limit=_MAX_THUMBNAIL)
            except ValueError:
                safe_thumb = None
            object.__setattr__(self, "thumbnail", safe_thumb)

    def to_track_meta(self) -> TrackMeta:
        """Convert validated YouTube metadata to display TrackMeta."""
        return {
            "title": self.title,
            "artist": self.channel or "YouTube",
            "album": None,
            "duration": self.duration or 0,
            "quality": "YouTube audio",
            "image": self.thumbnail,
            "share_url": f"https://www.youtube.com/watch?v={self.video_id}",
            "audio_resolution": None,
            "track_id": None,
            "source": "YouTube",
        }


def metadata_from_mapping(payload: object) -> YouTubeVideoMetadata:
    if not isinstance(payload, Mapping):
        raise TypeError
    try:
        availability = payload.get("availability")
        if availability not in (None, "NA", "public", "unlisted") or payload.get("has_drm") is True:
            raise ValueError
        video_id = payload.get("id")
        title = payload.get("title")
        channel = payload.get("uploader") or payload.get("channel")
        if not isinstance(video_id, str) or not isinstance(title, str):
            raise TypeError
        if channel is not None and not isinstance(channel, str):
            raise TypeError
        if title.strip():
            try:
                title = _safe_display(title, _MAX_TITLE)
            except ValueError:
                title = "YouTube video"
        if channel is not None:
            try:
                channel = _safe_display(channel, _MAX_CHANNEL)
            except ValueError:
                channel = None
        return YouTubeVideoMetadata(video_id, title, channel, payload.get("duration"), payload.get("thumbnail"))
    except Exception:  # noqa: BLE001 - provider output is untrusted
        raise ValueError from None


_metadata_from_mapping = metadata_from_mapping


def _canonical_video_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _canonical_playlist_url(playlist_id: str) -> str:
    return f"https://www.youtube.com/playlist?list={playlist_id}"


class YouTubeResolver(SubprocessExtractorWorker):
    """Resolve validated YouTube references through short-lived yt-dlp children."""

    # Compatibility aliases for existing internal/test callers.
    def _resolved_dependency_root(self) -> str:
        return self.dependency_root()

    def _common_args(self, deno: str | None, dependency_root: str) -> list[str]:
        return self.common_args(deno, dependency_root)

    @staticmethod
    def _parse_document(output: bytes) -> object:
        return SubprocessExtractorWorker.parse_document(output)

    @staticmethod
    def source_from_mapping(
        payload: object, *, validator: Callable[[object], str] = _valid_media_url,
    ) -> ResolvedSource:
        if not isinstance(payload, Mapping):
            raise TypeError
        try:
            url = validator(payload.get("url"))
            acodec = payload.get("acodec")
            vcodec = payload.get("vcodec")
            if not isinstance(acodec, str) or vcodec != "none":
                raise ValueError
            codec = acodec.strip()
            if not codec or codec.casefold() == "none":
                raise ValueError
            raw_headers = payload.get("http_headers")
            if not isinstance(raw_headers, Mapping):
                raise TypeError
            headers: dict[str, str] = {}
            for key, value in dict(raw_headers).items():
                if not isinstance(key, str):
                    continue
                canonical = _ALLOWED_HEADERS.get(key.casefold())
                if canonical is None:
                    continue
                if not isinstance(value, str) or has_control_char(key) or has_control_char(value):
                    raise ValueError
                headers[canonical] = value
            return ResolvedSource(
                url,
                headers,
                codec=codec,
                sample_rate=_positive_int(payload.get("asr")),
                channels=_positive_int(payload.get("audio_channels")),
                duration=normalize_duration_seconds(payload.get("duration")),
                start_delay=_start_delay(payload.get("available_at")),
            )
        except Exception:  # noqa: BLE001 - malformed provider mappings are untrusted
            raise ValueError from None

    @staticmethod
    def _source_from_mapping(
        payload: object, *, validator: Callable[[object], str] = _valid_media_url,
    ) -> ResolvedSource:
        return YouTubeResolver.source_from_mapping(payload, validator=validator)

    async def resolve(self, reference: SourceReference) -> ResolvedSource:
        if not isinstance(reference, SourceReference) or reference.kind is not SourceKind.YOUTUBE:
            raise SourceResolutionError() from None
        try:
            deno = await self.resolve_deno()
            dependency_root = await self.resolve_dependency_root()
            args = self.common_args(deno, dependency_root) + [
                "--force-ipv4",
                "--no-playlist",
                "--format",
                "bestaudio[acodec!=none][vcodec=none]/bestaudio[acodec!=none]/bestaudio",
                "--print",
                '{"url":%(url)j,"http_headers":%(http_headers)j,"acodec":%(acodec)j,"vcodec":%(vcodec)j,"asr":%(asr)j,"audio_channels":%(audio_channels)j,"duration":%(duration)j,"available_at":%(available_at)j}',
                _canonical_video_url(reference.identifier),
            ]
        except Exception:  # noqa: BLE001 - validation errors are deliberately sanitized
            raise PlaybackUnavailable() from None
        try:
            payload = self.parse_document(await self.run_child(args, deadline=_VIDEO_DEADLINE, ceiling=_MAX_STDOUT))
            return self.source_from_mapping(payload)
        except (PlaybackUnavailable, SourceResolutionError):
            raise
        except Exception:  # noqa: BLE001 - malformed output and provider failures are sanitized
            raise SourceResolutionError() from None

    async def fetch_metadata(self, reference: SourceReference) -> YouTubeVideoMetadata:
        if not isinstance(reference, SourceReference) or reference.kind is not SourceKind.YOUTUBE:
            raise SourceResolutionError() from None
        try:
            deno = await self.resolve_deno()
            dependency_root = await self.resolve_dependency_root()
            args = self.common_args(deno, dependency_root) + [
                "--no-playlist",
                "--print",
                _METADATA_TEMPLATE,
                _canonical_video_url(reference.identifier),
            ]
        except Exception:  # noqa: BLE001 - dependency validation errors are transient unavailability
            raise PlaybackUnavailable() from None
        try:
            payload = self.parse_document(await self.run_child(args, deadline=_VIDEO_DEADLINE, ceiling=_MAX_STDOUT))
            metadata = metadata_from_mapping(payload)
            if metadata.video_id != reference.identifier:
                raise ValueError
            return metadata
        except (PlaybackUnavailable, SourceResolutionError):
            raise
        except Exception:  # noqa: BLE001 - provider output is untrusted
            raise SourceResolutionError() from None

    async def fetch_playlist(self, playlist_id: str, limit: int) -> tuple[YouTubeVideoMetadata, ...]:
        if not isinstance(playlist_id, str) or not playlist_id.isascii() or not playlist_id or len(playlist_id) > 128 or any(
            char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for char in playlist_id
        ):
            raise SourceResolutionError() from None
        if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= _MAX_PLAYLIST_LIMIT:
            raise SourceResolutionError() from None
        try:
            # Flat playlist browsing uses InnerTube JSON and needs no JS runtime.
            dependency_root = await self.resolve_dependency_root()
            args = self.common_args(None, dependency_root) + [
                "--yes-playlist",
                "--flat-playlist",
                "--lazy-playlist",
                "--playlist-end",
                str(limit),
                "--print",
                _METADATA_TEMPLATE,
                _canonical_playlist_url(playlist_id),
            ]
        except Exception:  # noqa: BLE001 - dependency validation errors are transient unavailability
            raise PlaybackUnavailable() from None
        try:
            output = await self.run_child(
                args, deadline=_PLAYLIST_DEADLINE, ceiling=max(_MAX_STDOUT, limit * 4096), batch=True,
            )
            text = output.decode("utf-8")
            if sum(1 for line in text.splitlines() if line.strip()) > limit:
                raise ValueError
            results: list[YouTubeVideoMetadata] = []
            for line in text.splitlines():
                if len(results) >= limit:
                    break
                try:
                    metadata = metadata_from_mapping(json.loads(line))
                except (ValueError, TypeError, json.JSONDecodeError):
                    continue
                results.append(metadata)
            return tuple(results)
        except (PlaybackUnavailable, SourceResolutionError):
            raise
        except Exception:  # noqa: BLE001 - provider output is untrusted
            raise SourceResolutionError() from None


__all__ = [
    "SubprocessExtractorWorker",
    "YOUTUBE_METADATA_TEMPLATE",
    "YouTubeResolver",
    "YouTubeVideoMetadata",
    "normalize_duration_seconds",
    "parse_youtube_api_duration",
]
