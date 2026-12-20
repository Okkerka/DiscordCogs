"""Unicode-aware text identity helpers."""

import functools
import re
import unicodedata
from typing import Any

_ASCII_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_INVISIBLE_FILLER_RE = re.compile(r"[\u115f\u1160\u200b-\u200f\u2060-\u206f\u3164\ufeff\uffa0]")


def strip_invisible_fillers(text: str) -> str:
    """Remove invisible/blank Hangul and Unicode filler code points."""
    if text.isascii():
        return text
    return _INVISIBLE_FILLER_RE.sub("", text)


@functools.lru_cache(maxsize=2048)
def _normalize_str(text: str) -> str:
    if text.isascii():
        return " ".join(_ASCII_NON_ALNUM_RE.sub(" ", text.lower()).split())
    text = _INVISIBLE_FILLER_RE.sub(" ", text)
    normalized = unicodedata.normalize("NFKC", text).casefold()
    # Casefolding can introduce combining marks (e.g. "İ" becomes "i" plus
    # U+0307). Treating those as separators would split the word ("i stanbul"),
    # so drop them instead; every other non-alphanumeric character separates.
    alphanumeric = "".join(
        char if char.isalnum() else ("" if unicodedata.combining(char) else " ")
        for char in normalized
    )
    return " ".join(alphanumeric.split())


def normalize_identity_text(value: Any) -> str:
    """Normalize user-visible text for cache keys and recording identity."""
    return _normalize_str(str(value or ""))


def recording_signature(title: Any, artist: Any) -> str:
    """Return a Unicode-aware song identity across catalog IDs."""
    normalized_title = normalize_identity_text(title)
    normalized_artist = normalize_identity_text(artist)
    return f"{normalized_artist}\x00{normalized_title}" if normalized_title else ""
