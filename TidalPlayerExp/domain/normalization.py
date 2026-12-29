"""Pure parsing and formatting helpers with no Discord or provider dependency."""

import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Final

QUALITY_LABELS: Final = {
    "HI_RES_LOSSLESS": "HI-RES LOSSLESS (FLAC)",
    "LOSSLESS": "LOSSLESS (FLAC)",
    "HIGH": "HIGH (320kbps)",
    "LOW": "LOW (96kbps)",
}

FILTER_KEYWORDS: Final = frozenset(
    {
        "sped up", "slowed", "tiktok", "reverb", "8d audio", "bass boosted",
        "reverbed", "slowed down", "nightcore", "daycore",
    }
)
FILTER_REGEX: Final = re.compile(
    r"\b(?:" + "|".join(re.escape(kw) for kw in sorted(FILTER_KEYWORDS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)

YOUTUBE_SKIP_TITLES: Final = frozenset(
    {"[deleted video]", "deleted video", "private video", "[private video]"}
)
YOUTUBE_MIX_TITLE_RE: Final = re.compile(
    r"\b(?:\d+\s*(?:hour|hr)s?|full\s+album|megamix|non[- ]?stop|dj\s+set|compilation|playlist|mixtape|continuous\s+mix|music\s+mix|songs?\s+mix|mix\s+(?:vol|pt|part|#|\d+))\b",
    re.IGNORECASE,
)

ISRC_PATTERN: Final = re.compile(r"^isrc:([A-Z]{2}[A-Z0-9]{3}\d{7})$", re.IGNORECASE)


def clamp_text(value: str, limit: int) -> str:
    """Clamp text conservatively in UTF-16 units, including the ellipsis.

    Discord counts string length in UTF-16 code units, so a limit measured in
    code points would let emoji-heavy text exceed the limit it was given.
    """
    if limit <= 0:
        return ""
    if len(value) * 2 <= limit or (len(value) <= limit and value.isascii()):
        return value
    encoded = value.encode("utf-16-le", errors="replace")
    if len(encoded) <= limit * 2:
        return value
    return encoded[: (limit - 1) * 2].decode("utf-16-le", errors="ignore").rstrip("\\") + "…"


def make_tidal_url(content_type: str, content_id: Any) -> str:
    return f"https://listen.tidal.com/{content_type}/{content_id}"


def utc_now() -> datetime:
    return datetime.now(tz=timezone.utc)


def ensure_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def format_duration(seconds: int) -> str:
    safe_seconds = max(0, int(seconds))
    minutes, remainder = divmod(safe_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{remainder:02d}"
    return f"{minutes:02d}:{remainder:02d}"


def validate_search_query(value: object, *, max_length: int = 300) -> str:
    """Validate and strip a user-supplied search query against length and control chars."""
    if not isinstance(value, str):
        raise TypeError("Search query must be a string")
    query = value.strip()
    if (
        not query
        or len(query) > max_length
        or any(ord(char) < 32 or unicodedata.category(char) == "Cc" for char in query)
    ):
        raise ValueError(
            f"Search terms must be 1–{max_length} characters and contain no control characters."
        )
    return query
