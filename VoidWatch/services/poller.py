"""Dual-source Warframe fissure poller with ETag caching and DE worldState fallback."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import aiohttp

from ..core.models import Fissure, normalize_mission, normalize_tier
from ..core.worldstate_data import DE_FACTION_MAP, DE_MISSION_MAP, DE_NODE_MAP, DE_TIER_MAP

log = logging.getLogger("red.voidwatch.poller")

PRIMARY_URL = "https://api.warframestat.us/pc/fissures"
FALLBACK_URL = "https://api.warframe.com/cdn/worldState.php"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)
USER_AGENT = "Red-DiscordBot-VoidWatch/1.0 (+https://github.com/Okkerka/DiscordCogs)"

# If every active fissure from the primary source is already expired, treat the
# response as stale and immediately fall back to official DE worldState.php.
_MAX_BACKOFF_SECONDS = 600.0
_NODE_PLANET_RE = re.compile(r"^(?P<node>.+?)\s*\((?P<planet>[^)]+)\)\s*$")


def _parse_iso_timestamp(value: Any) -> int:
    if isinstance(value, (int, float)):
        return int(value / 1000) if value > 10_000_000_000 else int(value)
    if not isinstance(value, str) or not value.strip():
        return 0
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _parse_de_timestamp(raw: Any) -> int:
    if isinstance(raw, dict):
        date_obj = raw.get("$date")
        if isinstance(date_obj, dict) and "$numberLong" in date_obj:
            try:
                return int(int(date_obj["$numberLong"]) / 1000)
            except (TypeError, ValueError):
                return 0
        if isinstance(date_obj, (int, float)):
            return int(date_obj / 1000) if date_obj > 10_000_000_000 else int(date_obj)
        if isinstance(date_obj, str):
            return _parse_iso_timestamp(date_obj)
    return _parse_iso_timestamp(raw)


def _split_node_and_planet(raw_node: str) -> tuple[str, str]:
    cleaned = raw_node.strip()
    match = _NODE_PLANET_RE.match(cleaned)
    if match:
        return match.group("node").strip(), match.group("planet").strip()
    return cleaned, ""


def _canon_mission(raw: str) -> str:
    norm = normalize_mission(raw)
    if norm:
        return norm
    return raw.strip() or "Unknown"


def _canon_tier(raw: str) -> str:
    norm = normalize_tier(raw)
    if norm:
        return norm
    return raw.strip().title() or "Unknown"


def parse_warframestat_payload(
    data: Any,
    *,
    now_ts: float | None = None,
) -> tuple[list[Fissure], bool]:
    """Parse `api.warframestat.us/pc/fissures` JSON.

    Returns `(active_fissures, saw_any_entries)`.
    `saw_any_entries=True` with empty `active_fissures` signals a stale snapshot.
    """
    if not isinstance(data, list):
        raise ValueError("warframestat payload must be a JSON list.")

    now = time.time() if now_ts is None else now_ts
    fissures: list[Fissure] = []
    saw_any = False

    for entry in data:
        if not isinstance(entry, dict):
            continue
        saw_any = True
        if entry.get("expired") is True:
            continue
        if entry.get("active") is False:
            continue

        fissure_id = str(entry.get("id") or "").strip()
        if not fissure_id:
            continue

        expiry_ts = _parse_iso_timestamp(entry.get("expiry"))
        if expiry_ts <= 0 or expiry_ts <= now:
            continue

        activation_ts = _parse_iso_timestamp(entry.get("activation"))
        raw_node = str(entry.get("node") or entry.get("nodeKey") or "Unknown")
        node, planet = _split_node_and_planet(raw_node)

        tier = _canon_tier(str(entry.get("tier") or "Unknown"))
        mission = _canon_mission(str(entry.get("missionType") or entry.get("missionKey") or "Unknown"))
        enemy = str(entry.get("enemy") or entry.get("enemyKey") or "Unknown").strip()

        is_storm = bool(entry.get("isStorm", False))
        is_hard = bool(entry.get("isHard", False))
        if is_storm:
            mode = "void_storm"
        elif is_hard:
            mode = "steel_path"
        else:
            mode = "normal"

        fissures.append(
            Fissure(
                id=fissure_id,
                node=node,
                planet=planet,
                mission_type=mission,
                tier=tier,
                enemy=enemy,
                mode=mode,
                expiry_ts=expiry_ts,
                activation_ts=activation_ts,
                source="warframestat",
            )
        )

    fissures.sort(key=lambda f: (f.mode, f.tier, f.expiry_ts, f.node))
    return fissures, saw_any


def parse_de_worldstate_payload(
    data: Any,
    *,
    now_ts: float | None = None,
) -> list[Fissure]:
    """Parse official DE `worldState.php` (`ActiveMissions` + `VoidStorms`)."""
    if not isinstance(data, dict):
        raise ValueError("DE worldState payload must be a JSON object.")

    now = time.time() if now_ts is None else now_ts
    fissures: list[Fissure] = []

    # 1. Standard & Steel Path Void Fissures
    active_missions = data.get("ActiveMissions") or ()
    if isinstance(active_missions, list):
        for entry in active_missions:
            if not isinstance(entry, dict):
                continue
            oid = entry.get("_id")
            fissure_id = str(oid.get("$oid") if isinstance(oid, dict) else oid or "").strip()
            if not fissure_id:
                continue

            expiry_ts = _parse_de_timestamp(entry.get("Expiry"))
            if expiry_ts <= 0 or expiry_ts <= now:
                continue
            activation_ts = _parse_de_timestamp(entry.get("Activation"))

            node_key = str(entry.get("Node") or "").strip()
            mapped = DE_NODE_MAP.get(node_key)
            if mapped is not None:
                node_name, planet, default_faction, default_mission = mapped
            else:
                node_name = node_key or "Unknown"
                planet = ""
                default_faction = "Unknown"
                default_mission = "Unknown"

            raw_tier = str(entry.get("Modifier") or "")
            tier = DE_TIER_MAP.get(raw_tier, _canon_tier(raw_tier))

            raw_mission = str(entry.get("MissionType") or "")
            mission = DE_MISSION_MAP.get(raw_mission)
            if not mission:
                mission = default_mission if default_mission != "Unknown" else _canon_mission(raw_mission.removeprefix("MT_").replace("_", " ").title())
            # Lua Yuvarium/Circulus are Conjunction Survival
            if mission == "Survival" and node_name in ("Yuvarium", "Circulus"):
                mission = "Conjunction Survival"

            is_hard = bool(entry.get("Hard", False))
            mode = "steel_path" if is_hard else "normal"

            fissures.append(
                Fissure(
                    id=fissure_id,
                    node=node_name,
                    planet=planet,
                    mission_type=mission,
                    tier=tier,
                    enemy=default_faction,
                    mode=mode,
                    expiry_ts=expiry_ts,
                    activation_ts=activation_ts,
                    source="de_worldstate",
                )
            )

    # 2. Railjack Void Storms
    void_storms = data.get("VoidStorms") or ()
    if isinstance(void_storms, list):
        for entry in void_storms:
            if not isinstance(entry, dict):
                continue
            oid = entry.get("_id")
            fissure_id = str(oid.get("$oid") if isinstance(oid, dict) else oid or "").strip()
            if not fissure_id:
                continue

            expiry_ts = _parse_de_timestamp(entry.get("Expiry"))
            if expiry_ts <= 0 or expiry_ts <= now:
                continue
            activation_ts = _parse_de_timestamp(entry.get("Activation"))

            node_key = str(entry.get("Node") or "").strip()
            mapped = DE_NODE_MAP.get(node_key)
            if mapped is not None:
                node_name, planet, default_faction, default_mission = mapped
            else:
                node_name = node_key or "Unknown"
                planet = "Proxima"
                default_faction = "Unknown"
                default_mission = "Skirmish"

            raw_tier = str(entry.get("ActiveMissionTier") or entry.get("Modifier") or "")
            tier = DE_TIER_MAP.get(raw_tier, _canon_tier(raw_tier))

            raw_faction = str(entry.get("Faction") or "")
            enemy = DE_FACTION_MAP.get(raw_faction, default_faction)

            fissures.append(
                Fissure(
                    id=fissure_id,
                    node=node_name,
                    planet=planet,
                    mission_type=default_mission,
                    tier=tier,
                    enemy=enemy,
                    mode="void_storm",
                    expiry_ts=expiry_ts,
                    activation_ts=activation_ts,
                    source="de_worldstate",
                )
            )

    fissures.sort(key=lambda f: (f.mode, f.tier, f.expiry_ts, f.node))
    return fissures


@dataclass(frozen=True, slots=True)
class PollResult:
    """Outcome of one poll attempt."""

    fissures: list[Fissure]
    not_modified: bool
    source: str
    latency_ms: float
    retry_after: float | None = None
    error_category: str | None = None


@dataclass(slots=True)
class PollerStats:
    """Lightweight in-memory telemetry for `[p]vwset status`."""

    total_polls: int = 0
    hits_304: int = 0
    primary_ok: int = 0
    fallback_ok: int = 0
    errors: int = 0
    last_source: str = "none"
    last_latency_ms: float = 0.0
    last_poll_ts: float = 0.0
    last_error_category: str | None = None
    consecutive_failures: int = 0
    next_poll_ts: float = 0.0

    @property
    def hit_rate_304(self) -> float:
        if self.total_polls <= 0:
            return 0.0
        return (self.hits_304 / self.total_polls) * 100.0


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        delay = float(header_value.strip())
    except ValueError:
        return None
    return max(5.0, min(_MAX_BACKOFF_SECONDS, delay))


class FissurePoller:
    """Manages one shared aiohttp session with ETag caching and DE fallback."""

    def __init__(
        self,
        *,
        primary_url: str = PRIMARY_URL,
        fallback_url: str = FALLBACK_URL,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.primary_url = primary_url
        self.fallback_url = fallback_url
        self._session = session
        self._owns_session = session is None
        self._etag: str | None = None
        self._last_modified: str | None = None
        self._de_etag: str | None = None
        self._de_last_modified: str | None = None
        self.cached_fissures: list[Fissure] = []
        self.stats = PollerStats()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=REQUEST_TIMEOUT,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def get_active_fissures(self, *, now_ts: float | None = None) -> list[Fissure]:
        """Return currently unexpired fissures from the RAM cache."""
        now = time.time() if now_ts is None else now_ts
        return [f for f in self.cached_fissures if not f.is_expired(now)]

    def compute_sleep_seconds(
        self,
        base_interval: int,
        retry_after: float | None = None,
        *,
        active_fissures: list[Fissure] | None = None,
        now_ts: float | None = None,
    ) -> float:
        """Compute next sleep duration with jitter, backoff, and expiry alignment."""
        if retry_after is not None:
            delay = min(_MAX_BACKOFF_SECONDS, max(float(base_interval), retry_after))
        elif self.stats.consecutive_failures > 0:
            exponent = min(5, self.stats.consecutive_failures)
            delay = min(_MAX_BACKOFF_SECONDS, float(base_interval) * (2 ** exponent))
        else:
            delay = float(base_interval)
            fissures = active_fissures if active_fissures is not None else self.cached_fissures
            if fissures:
                now = time.time() if now_ts is None else now_ts
                future_expiries = [f.expiry_ts for f in fissures if f.expiry_ts > now]
                if future_expiries:
                    target = (min(future_expiries) - now) + 15.0
                    if 15.0 <= target < delay:
                        delay = target
        # Small +/- 10% jitter to avoid thundering herds
        jitter = delay * random.uniform(-0.1, 0.1)
        return max(15.0, delay + jitter)

    async def _fetch_primary(self, session: aiohttp.ClientSession, *, force: bool) -> PollResult:
        headers: dict[str, str] = {}
        if not force:
            if self._etag:
                headers["If-None-Match"] = self._etag
            if self._last_modified:
                headers["If-Modified-Since"] = self._last_modified

        start = time.monotonic()
        async with session.get(self.primary_url, headers=headers) as resp:
            latency_ms = (time.monotonic() - start) * 1000.0
            if resp.status == 304:
                return PollResult(
                    fissures=self.get_active_fissures(),
                    not_modified=True,
                    source="warframestat",
                    latency_ms=latency_ms,
                )
            if resp.status == 429:
                return PollResult(
                    fissures=[],
                    not_modified=False,
                    source="warframestat",
                    latency_ms=latency_ms,
                    retry_after=_parse_retry_after(resp.headers.get("Retry-After")),
                    error_category="primary_rate_limited",
                )
            if resp.status >= 400:
                return PollResult(
                    fissures=[],
                    not_modified=False,
                    source="warframestat",
                    latency_ms=latency_ms,
                    error_category=f"primary_http_{resp.status}",
                )

            payload = await resp.json(content_type=None)
            fissures, saw_any = parse_warframestat_payload(payload)
            if saw_any and not fissures:
                # Primary returned entries, all already expired -> stale snapshot
                return PollResult(
                    fissures=[],
                    not_modified=False,
                    source="warframestat",
                    latency_ms=latency_ms,
                    error_category="primary_stale",
                )

            new_etag = resp.headers.get("ETag")
            new_lm = resp.headers.get("Last-Modified")
            if new_etag:
                self._etag = new_etag
            if new_lm:
                self._last_modified = new_lm

            return PollResult(
                fissures=fissures,
                not_modified=False,
                source="warframestat",
                latency_ms=latency_ms,
            )

    async def _fetch_fallback(self, session: aiohttp.ClientSession, *, force: bool) -> PollResult:
        headers: dict[str, str] = {}
        if not force:
            if self._de_etag:
                headers["If-None-Match"] = self._de_etag
            if self._de_last_modified:
                headers["If-Modified-Since"] = self._de_last_modified

        start = time.monotonic()
        async with session.get(self.fallback_url, headers=headers) as resp:
            latency_ms = (time.monotonic() - start) * 1000.0
            if resp.status == 304:
                return PollResult(
                    fissures=self.get_active_fissures(),
                    not_modified=True,
                    source="de_worldstate",
                    latency_ms=latency_ms,
                )
            if resp.status >= 400:
                return PollResult(
                    fissures=[],
                    not_modified=False,
                    source="de_worldstate",
                    latency_ms=latency_ms,
                    retry_after=_parse_retry_after(resp.headers.get("Retry-After")),
                    error_category=f"fallback_http_{resp.status}",
                )

            payload = await resp.json(content_type=None)
            fissures = parse_de_worldstate_payload(payload)
            new_etag = resp.headers.get("ETag")
            new_lm = resp.headers.get("Last-Modified")
            if new_etag:
                self._de_etag = new_etag
            if new_lm:
                self._de_last_modified = new_lm

            return PollResult(
                fissures=fissures,
                not_modified=False,
                source="de_worldstate",
                latency_ms=latency_ms,
            )

    async def poll(self, *, force: bool = False) -> PollResult:
        """Fetch fissures from primary, automatically falling back to DE worldState."""
        session = await self._ensure_session()
        self.stats.total_polls += 1
        self.stats.last_poll_ts = time.time()

        primary_err: str | None = None
        retry_after: float | None = None
        try:
            result = await self._fetch_primary(session, force=force)
            if result.error_category is None:
                self.stats.last_source = result.source
                self.stats.last_latency_ms = result.latency_ms
                self.stats.last_error_category = None
                self.stats.consecutive_failures = 0
                if result.not_modified:
                    self.stats.hits_304 += 1
                else:
                    self.stats.primary_ok += 1
                    self.cached_fissures = result.fissures
                return result
            primary_err = result.error_category
            retry_after = result.retry_after
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            primary_err = f"primary_{type(exc).__name__}"

        log.debug("Primary fissure poll failed (%s); trying DE worldState fallback.", primary_err)

        try:
            fallback = await self._fetch_fallback(session, force=force)
            if fallback.error_category is None:
                self.stats.last_source = fallback.source
                self.stats.last_latency_ms = fallback.latency_ms
                self.stats.last_error_category = primary_err
                self.stats.consecutive_failures = 0
                if fallback.not_modified:
                    self.stats.hits_304 += 1
                else:
                    self.stats.fallback_ok += 1
                    self.cached_fissures = fallback.fissures
                return fallback
            err_cat = f"{primary_err}|{fallback.error_category}"
            retry_after = retry_after or fallback.retry_after
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            err_cat = f"{primary_err}|fallback_{type(exc).__name__}"

        self.stats.errors += 1
        self.stats.consecutive_failures += 1
        self.stats.last_error_category = err_cat
        log.warning("Both fissure sources failed (%s).", err_cat)
        return PollResult(
            fissures=[],
            not_modified=False,
            source="none",
            latency_ms=0.0,
            retry_after=retry_after,
            error_category=err_cat,
        )
