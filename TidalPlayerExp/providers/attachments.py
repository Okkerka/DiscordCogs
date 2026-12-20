"""Short-lived, private resolution of Discord CDN attachment audio."""
from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit

from ..domain.media_hosts import has_control_char
from ..domain.models import TrackMeta
from ..playback.errors import PlaybackUnavailable, SourceResolutionError
from ..playback.models import ResolvedSource, SourceKind, SourceReference
from ..domain.normalization import clamp_text

_MAX_ATTACHMENT_SIZE = 50 * 1024 * 1024
_MAX_ENTRIES = 1_000
_MAX_TTL_SECONDS = 12 * 60 * 60
_MAX_URL_LENGTH = 8_192
_TOKEN = re.compile(r"[0-9a-f]{32}\Z")
_SIGNED_EXPIRY = re.compile(r"[0-9a-fA-F]{1,16}\Z")
_MEDIA_EXTENSIONS = frozenset({
    "mp3", "m4a", "flac", "wav", "ogg", "opus", "aac", "aif", "aiff", "wma",
    "mp4", "webm", "mkv", "mov", "avi", "m4v", "mpeg", "mpg", "mka", "3gp",
})
_GENERIC_MIME_TYPES = frozenset({
    "", "application/octet-stream", "binary/octet-stream", "application/binary",
    "application/x-octet-stream", "application/ogg", "application/mp4",
})

_ERR_CDN = "Upload a file attached to this Discord message from the Discord CDN."
_ERR_LINK = "The uploaded file has an invalid attachment link."
_ERR_FORMAT = "Upload a supported audio or video file, such as MP3, FLAC, WAV, MP4, WebM, MOV, or MKV."
_ERR_SIZE = "Uploaded files must be between 1 byte and 50 MiB."
_ERR_EXPIRED = "This attachment is no longer available. Re-upload the file and try again."
_ERR_CAPACITY = "Too many uploaded files are waiting to play. Try again shortly."


class AttachmentResolutionError(SourceResolutionError):
    """A fixed public error that does not disclose an attachment URL or token."""

    _DEFAULT_MESSAGE = _ERR_EXPIRED


@dataclass(slots=True, repr=False)
class _StoredAttachment:
    """Private URL plus its strict expiry; its representation is intentionally inert."""

    url: str = field(repr=False)
    expires_at: float
    leases: int = 0

    def __repr__(self) -> str:
        return "StoredAttachment(<redacted>)"


class AttachmentResolver:
    """Resolve only attachments admitted from Discord's attachment CDN.

    The signed URL never leaves this bounded in-memory registry except at the
    final ``ResolvedSource`` boundary consumed by FFmpeg.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        max_entries: int = _MAX_ENTRIES,
    ) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or not 1 <= max_entries <= _MAX_ENTRIES:
            raise ValueError("Attachment registry capacity is invalid")
        self._clock = clock
        self._max_entries = max_entries
        self._entries: dict[str, _StoredAttachment] = {}
        self._closed = False

    def _purge_expired(self, now: float) -> None:
        for identifier, stored in tuple(self._entries.items()):
            if stored.expires_at <= now:
                self._entries.pop(identifier, None)

    @staticmethod
    def _file_details(attachment: object) -> tuple[str, str]:
        filename = getattr(attachment, "filename", None)
        content_type = getattr(attachment, "content_type", None)
        if not isinstance(filename, str) or not filename or has_control_char(filename):
            raise ValueError(_ERR_FORMAT)
        if content_type is not None and not isinstance(content_type, str):
            raise ValueError(_ERR_FORMAT)  # noqa: TRY004 - admission errors have one public type
        stem, separator, extension = filename.rpartition(".")
        if not separator or not stem:
            raise ValueError(_ERR_FORMAT)
        # Discord's MIME label is optional and advisory, not a media probe.
        # Keep the extension allowlist, then let FFmpeg validate and select audio.
        mime = (content_type or "").split(";", 1)[0].strip().casefold()
        if extension.casefold() not in _MEDIA_EXTENSIONS or (
            mime not in _GENERIC_MIME_TYPES and not mime.startswith(("audio/", "video/"))
        ):
            raise ValueError(_ERR_FORMAT)
        return filename, stem

    @staticmethod
    def _validated_url(attachment: object, filename: str, now: float) -> tuple[str, float]:
        raw_url = getattr(attachment, "url", None)
        if (
            not isinstance(raw_url, str) or not raw_url or len(raw_url) > _MAX_URL_LENGTH
            or any(char.isspace() for char in raw_url) or has_control_char(raw_url) or "\\" in raw_url
        ):
            raise ValueError(_ERR_LINK)
        try:
            parts = urlsplit(raw_url)
            port = parts.port
        except ValueError:
            raise ValueError(_ERR_CDN) from None
        if (
            parts.scheme.lower() != "https"
            or parts.hostname not in {"cdn.discordapp.com", "media.discordapp.net"}
            or port not in {None, 443}
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
        ):
            raise ValueError(_ERR_CDN)

        path_parts = parts.path.split("/")
        # Interaction uploads use a separate CDN path from message attachments.
        # Keep its signed URL unchanged: these paths are not interchangeable.
        if (
            len(path_parts) != 5 or path_parts[0]
            or path_parts[1] not in {"attachments", "ephemeral-attachments"}
        ):
            raise ValueError(_ERR_LINK)
        parent_id, attachment_id, encoded_filename = path_parts[2:]
        if not (
            parent_id.isascii() and parent_id.isdecimal()
            and attachment_id.isascii() and attachment_id.isdecimal()
        ):
            raise ValueError(_ERR_LINK)
        try:
            decoded_filename = unquote(encoded_filename, encoding="utf-8", errors="strict")
        except UnicodeDecodeError:
            raise ValueError(_ERR_LINK) from None
        if (
            decoded_filename != filename or not decoded_filename
            or decoded_filename in {".", ".."}
            or "/" in decoded_filename or "\\" in decoded_filename
            or has_control_char(decoded_filename)
        ):
            raise ValueError(_ERR_LINK)

        expires_at = now + _MAX_TTL_SECONDS
        expiry_values = parse_qs(parts.query, keep_blank_values=True, max_num_fields=64).get("ex")
        if expiry_values is not None:
            if len(expiry_values) != 1 or _SIGNED_EXPIRY.fullmatch(expiry_values[0]) is None:
                raise ValueError(_ERR_LINK)
            expires_at = min(expires_at, float(int(expiry_values[0], 16)))
        if expires_at <= now:
            raise ValueError(_ERR_EXPIRED)
        return raw_url, expires_at

    def register(self, attachment: object) -> tuple[SourceReference, TrackMeta]:
        """Admit one real Discord attachment and return an opaque playback reference."""
        if self._closed:
            raise ValueError("File playback is shutting down. Try again after the cog reloads.")
        now = self._clock()
        self._purge_expired(now)
        if len(self._entries) >= self._max_entries:
            raise ValueError(_ERR_CAPACITY)
        size = getattr(attachment, "size", None)
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= _MAX_ATTACHMENT_SIZE:
            raise ValueError(_ERR_SIZE)
        filename, title = self._file_details(attachment)
        url, expires_at = self._validated_url(attachment, filename, now)

        identifier = secrets.token_hex(16)
        while identifier in self._entries:
            identifier = secrets.token_hex(16)
        reference = SourceReference(SourceKind.ATTACHMENT, identifier)
        self._entries[identifier] = _StoredAttachment(url, expires_at)
        metadata: TrackMeta = {
            "title": clamp_text(title, 200), "artist": "Uploaded file", "album": None,
            "duration": 0, "quality": "File audio", "audio_resolution": None,
            "track_id": None, "image": None, "share_url": None, "source": "Uploaded file",
        }
        return reference, metadata

    async def resolve(self, reference: SourceReference) -> ResolvedSource:
        """Return a live CDN URL only for a registered opaque attachment reference."""
        if self._closed:
            raise PlaybackUnavailable()
        now = self._clock()
        self._purge_expired(now)
        if (
            not isinstance(reference, SourceReference)
            or reference.kind is not SourceKind.ATTACHMENT
            or _TOKEN.fullmatch(reference.identifier) is None
        ):
            raise AttachmentResolutionError()
        stored = self._entries.get(reference.identifier)
        if stored is None:
            raise AttachmentResolutionError()
        return ResolvedSource(stored.url, {}, media_only=True)

    def retain(self, reference: SourceReference) -> None:
        """Keep a registered link for one admitted entry, on the bot event loop."""
        if reference.kind is SourceKind.ATTACHMENT:
            stored = self._entries.get(reference.identifier)
            if stored is not None:
                stored.leases += 1

    def release(self, reference: SourceReference) -> None:
        """Forget a link as soon as its last playback owner has released it."""
        if reference.kind is SourceKind.ATTACHMENT:
            stored = self._entries.get(reference.identifier)
            if stored is not None and stored.leases > 0:
                stored.leases -= 1
                if stored.leases == 0:
                    self._entries.pop(reference.identifier, None)

    def discard(self, reference: SourceReference) -> None:
        """Forget an unowned upload without invalidating admitted copies."""
        if reference.kind is SourceKind.ATTACHMENT:
            stored = self._entries.get(reference.identifier)
            if stored is not None and stored.leases == 0:
                self._entries.pop(reference.identifier, None)

    async def close(self) -> None:
        """Forget every private signed URL during cog shutdown."""
        self._closed = True
        self._entries.clear()
