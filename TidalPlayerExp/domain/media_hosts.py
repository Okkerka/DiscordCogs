"""One host policy for every outbound media request.

The resolver and the FFmpeg boundary must agree on what a media host is: a
host that can reach the local network, a cloud metadata endpoint, or a
multicast or reserved range is never a media host. Non-canonical IPv4
spellings are rejected as well, because ``inet_aton`` still accepts forms
such as ``2852039166`` (169.254.169.254) that would otherwise hide a
link-local address behind a public-looking host.
"""
from __future__ import annotations

import functools
import ipaddress
import re
from typing import Final
from urllib.parse import urlsplit

PUBLIC: Final = "public"
LOOPBACK: Final = "loopback"
BLOCKED: Final = "blocked"

_LOCAL_SUFFIXES: Final = (".local", ".internal", ".localdomain", ".home.arpa")
_BLOCKED_HOSTS: Final = frozenset({"metadata.goog"})
_NAT64_PREFIX: Final = ipaddress.IPv6Network("64:ff9b::/96")
_CONTROL_CHAR_RE: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_HOSTNAME: Final = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z0-9-]*[a-z][a-z0-9-]*)\Z"
)
_HEX_PART: Final = re.compile(r"0[xX][0-9a-fA-F]+\Z")
_OCTAL_PART: Final = re.compile(r"0[0-7]+\Z")
_DEC_PART: Final = re.compile(r"[0-9]+\Z")


def has_control_char(value: str) -> bool:
    """Return True if *value* contains any Unicode control character (category Cc)."""
    return _CONTROL_CHAR_RE.search(value) is not None


def _legacy_number(part: str) -> int | None:
    """Parse one component the way ``inet_aton`` does: decimal, hex, or octal."""
    if not part:
        return None
    if _HEX_PART.fullmatch(part):
        return int(part, 16)
    if _OCTAL_PART.fullmatch(part):
        return int(part, 8)
    if _DEC_PART.fullmatch(part):
        return int(part, 10)
    return None


def _legacy_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Parse the IPv4 spellings ``inet_aton`` still accepts.

    ``2852039166``, ``0xa9fea9fe`` and ``169.254.169.254.`` are all valid
    addresses for a resolver, so they must be classified, not treated as
    unknown public hostnames.
    """
    parts = host.split(".")
    if not 1 <= len(parts) <= 4:
        return None
    numbers: list[int] = []
    for part in parts:
        value = _legacy_number(part)
        if value is None or value < 0:
            return None
        numbers.append(value)
    if len(numbers) == 1:
        if numbers[0] > 0xFFFFFFFF:
            return None
        octets = (
            numbers[0] >> 24,
            (numbers[0] >> 16) & 0xFF,
            (numbers[0] >> 8) & 0xFF,
            numbers[0] & 0xFF,
        )
    elif len(numbers) == 2:
        if numbers[0] > 0xFF or numbers[1] > 0xFFFFFF:
            return None
        octets = (
            numbers[0],
            (numbers[1] >> 16) & 0xFF,
            (numbers[1] >> 8) & 0xFF,
            numbers[1] & 0xFF,
        )
    elif len(numbers) == 3:
        if numbers[0] > 0xFF or numbers[1] > 0xFF or numbers[2] > 0xFFFF:
            return None
        octets = (numbers[0], numbers[1], (numbers[2] >> 8) & 0xFF, numbers[2] & 0xFF)
    else:
        if any(number > 0xFF for number in numbers):
            return None
        octets = tuple(numbers)  # type: ignore[assignment]
    return ipaddress.IPv4Address(
        (octets[0] << 24) | (octets[1] << 16) | (octets[2] << 8) | octets[3]
    )


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return _legacy_ipv4(host)


@functools.lru_cache(maxsize=256)
def _classify_media_host_cached(hostname: str) -> str:
    if not hostname or not hostname.isascii():
        return BLOCKED
    if hostname.startswith("[") or hostname.endswith("]"):
        if not (hostname.startswith("[") and hostname.endswith("]") and hostname.count("[") == 1 and hostname.count("]") == 1):
            return BLOCKED
        host = hostname[1:-1]
    else:
        host = hostname
    host = host.lower().removesuffix(".")
    if not host or host.endswith("."):
        return BLOCKED
    if host == "localhost" or host.endswith(".localhost"):
        return LOOPBACK
    if host in _BLOCKED_HOSTS or host.endswith(_LOCAL_SUFFIXES):
        return BLOCKED
    # Skip expensive ipaddress.ip_address() ValueError on normal DNS names:
    # legacy/canonical IPv4 and IPv6 literals either contain ":" or have a
    # leading digit in their final label.
    last_label = host.rsplit(".", 1)[-1]
    address = _ip_literal(host) if (":" in host or (last_label and "0" <= last_label[0] <= "9")) else None
    if address is not None:
        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped is not None:
                address = address.ipv4_mapped
            elif address in _NAT64_PREFIX:
                address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if address.is_loopback:
            return LOOPBACK
        # is_global is False for every non-routable range, including shared
        # carrier-grade NAT space (100.64.0.0/10) that the individual flags
        # above would classify as public. Keep the explicit flags too:
        # multicast is reported as global by the standard library.
        if (
            address.is_private
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
            or address.is_unspecified
            or not address.is_global
        ):
            return BLOCKED
        return PUBLIC
    if _HOSTNAME.fullmatch(host) is None:
        return BLOCKED
    return PUBLIC


def classify_media_host(hostname: str) -> str:
    """Classify a hostname as public, loopback, or blocked.

    Loopback is reported separately because a local media source is a
    legitimate pattern for the FFmpeg boundary, while the provider resolver
    must never talk to the local network.
    """
    if not isinstance(hostname, str):
        return BLOCKED
    return _classify_media_host_cached(hostname)


def validate_media_url(
    value: object,
    *,
    limit: int | None = None,
    allow_loopback: bool = False,
    allow_http: bool = False,
    strict_port: bool = True,
) -> str:
    """Validate an outbound media URL against control chars, credentials, and host policy."""
    if (
        not isinstance(value, str)
        or not value
        or (limit is not None and len(value) > limit)
        or "\\" in value
        or any(char.isspace() for char in value)
        or has_control_char(value)
    ):
        raise ValueError("Invalid media URL")
    try:
        parts = urlsplit(value)
        port = parts.port
        hostname = parts.hostname
    except (TypeError, ValueError):
        raise ValueError("Invalid media URL") from None
    scheme = parts.scheme.lower()
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if (
        scheme not in allowed_schemes
        or not hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("Invalid media URL")
    if strict_port and scheme == "https" and port not in (None, 443):
        raise ValueError("Invalid media URL")
    classification = classify_media_host(hostname)
    if classification == PUBLIC or (allow_loopback and classification == LOOPBACK):
        return value
    raise ValueError("Blocked media host")
