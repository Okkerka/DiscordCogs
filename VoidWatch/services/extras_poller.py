"""Poller and parsers for Arbitrations (browse.wf + arbi.guide), Invasions, Baro, and Cycles."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

from ..core.arbi_data import (
    ARBI_NODE_META,
    ARBI_TIER_COLORS,
    ArbiNodeMeta,
    DEFAULT_F_TIER_VE_HR,
    NAME_TO_ARBI_META,
    lookup_arbi_meta,
)
from ..core.models import (
    Arbitration,
    BaroState,
    CycleState,
    ExtraAlertEvent,
    RareInvasion,
)
from ..core.worldstate_data import DE_NODE_MAP
from .poller import REQUEST_TIMEOUT, USER_AGENT, _parse_iso_timestamp

log = logging.getLogger("red.voidwatch.extras")

ARBYS_TXT_URL = "https://browse.wf/arbys.txt"
ARBY_TIERS_JS_URL = "https://browse.wf/supplemental-data/arbyTiers.js"
ARBI_GUIDE_URL = "https://arbi.guide/"
WFSTAT_ARBI_URL = "https://api.warframestat.us/pc/arbitration"
WFSTAT_INVASIONS_URL = "https://api.warframestat.us/pc/invasions"
WFSTAT_BARO_URL = "https://api.warframestat.us/pc/voidTrader"
WFSTAT_CYCLE_URLS: dict[str, str] = {
    "cetus": "https://api.warframestat.us/pc/cetusCycle",
    "cambion": "https://api.warframestat.us/pc/cambionCycle",
    "vallis": "https://api.warframestat.us/pc/vallisCycle",
    "duviri": "https://api.warframestat.us/pc/duviriCycle",
}

META_REFRESH_INTERVAL = 86400.0  # 24h for arbyTiers.js & arbi.guide
SCHEDULE_REFRESH_INTERVAL = 21600.0  # 6h for browse.wf/arbys.txt

_ARBY_TIER_JS_RE = re.compile(r'((?:SolNode|ClanNode|SettlementNode)\d+)\s*:\s*"([SABCDF])"')
_EXPECTED_VE_AFTER_RE = re.compile(
    r"Expected\s+VE\s+(?:(?:for|on)\s+([^.,;]+?)\s+)?(?:is\s+)?(\d{3,4})\s*[-–]\s*(\d{3,4})",
    re.I,
)
_EXPECTED_VE_BEFORE_RE = re.compile(
    r"([A-Za-z0-9/,\s'ö-]+?)\s+expected\s+VE\s+(?:is\s+)?(\d{3,4})\s*[-–]\s*(\d{3,4})",
    re.I,
)
_DIFFICULTY_RE = re.compile(r"Difficulty:\s*(.+)", re.I)
_NODE_SPLIT_RE = re.compile(r"^(?P<node>.+?)\s*\((?P<planet>[^)]+)\)\s*$")


# ---------------------------------------------------------------------------
# Arbitration Metadata & Schedule Parsers
# ---------------------------------------------------------------------------


def parse_arby_tiers_js(text: str) -> dict[str, str]:
    """Parse `browse.wf/supplemental-data/arbyTiers.js` into `{node_id: tier}`."""
    result: dict[str, str] = {}
    for node_id, tier in _ARBY_TIER_JS_RE.findall(text):
        result[node_id] = tier.upper()
    return result


def parse_arbi_guide_html(html: str) -> dict[str, dict[str, Any]]:
    """Parse `https://arbi.guide/` HTML for Expected VE/hr ranges and difficulty per node.

    Returns mapping: `normalized_node_name -> {"ve_hr_min": int, "ve_hr_max": int, "difficulty": str}`.
    """
    cleaned = re.sub(r"<(style|script)\b[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
    text = re.sub(r"<(?:br|/p|/li|/tr|/h[1-6]|/div)[^>]*>", "\n", cleaned)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&rsquo;", "'")
        .replace("&#39;", "'")
        .replace("&amp;", "&")
        .replace("&ndash;", "-")
        .replace("&mdash;", "-")
        .replace("&ouml;", "ö")
    )
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]

    known_names = sorted(NAME_TO_ARBI_META.keys(), key=len, reverse=True)
    parsed: dict[str, dict[str, Any]] = {}
    current_group: list[str] = []
    current_diff: str = "Unknown"

    def _find_names(segment: str) -> list[str]:
        low = segment.lower().replace("ö", "o")
        found: list[str] = []
        for name in known_names:
            name_ascii = name.replace("ö", "o")
            if len(name_ascii) < 3:
                continue
            if re.search(rf"\b{re.escape(name_ascii)}\b", low):
                canon = NAME_TO_ARBI_META[name].name.lower()
                if canon not in found:
                    found.append(canon)
        return found

    for line in lines:
        diff_match = _DIFFICULTY_RE.search(line)
        if diff_match:
            diff_val = diff_match.group(1).strip()
            # Keep concise text if single global difficulty
            if ":" not in diff_val:
                current_diff = diff_val.strip(" .")
            else:
                current_diff = diff_val[:80]
            continue

        # Track section headers listing node names (e.g. "Casta, Seimeni, Cinxia")
        if len(line) <= 80 and "expected ve" not in line.lower():
            hdr_names = _find_names(line)
            if hdr_names and ("," in line or len(hdr_names) == 1):
                current_group = hdr_names
                current_diff = "Unknown"

        matched_any = False
        for pattern in (_EXPECTED_VE_AFTER_RE, _EXPECTED_VE_BEFORE_RE):
            for m in pattern.finditer(line):
                target_text, lo_str, hi_str = (m.group(1) or ""), m.group(2), m.group(3)
                try:
                    lo_val, hi_val = int(lo_str), int(hi_str)
                except ValueError:
                    continue
                if not (100 <= lo_val <= hi_val <= 3000):
                    continue
                targets = _find_names(target_text)
                if not targets:
                    targets = current_group
                for t in targets:
                    entry = parsed.setdefault(t, {})
                    entry["ve_hr_min"] = lo_val
                    entry["ve_hr_max"] = hi_val
                    if current_diff != "Unknown":
                        entry.setdefault("difficulty", current_diff)
                matched_any = True
        _ = matched_any

    return parsed


def merge_arbi_metadata(
    tiers_by_id: dict[str, str] | None = None,
    guide_by_name: dict[str, dict[str, Any]] | None = None,
) -> dict[str, ArbiNodeMeta]:
    """Merge live `arbyTiers.js` and `arbi.guide` updates onto bundled baseline."""
    merged: dict[str, ArbiNodeMeta] = dict(ARBI_NODE_META)
    for node_id, base in list(merged.items()):
        if node_id.endswith("_alt"):
            continue
        tier = (tiers_by_id or {}).get(node_id, base.tier)
        guide_info = (guide_by_name or {}).get(base.name.lower()) or (guide_by_name or {}).get(
            base.name.lower().replace("ö", "o")
        )
        ve_min = base.ve_hr_min
        ve_max = base.ve_hr_max
        diff = base.difficulty
        if guide_info:
            ve_min = int(guide_info.get("ve_hr_min", ve_min))
            ve_max = int(guide_info.get("ve_hr_max", ve_max))
            if guide_info.get("difficulty") and diff == "Unknown":
                diff = str(guide_info["difficulty"])
        merged[node_id] = ArbiNodeMeta(
            node_id=base.node_id,
            name=base.name,
            planet=base.planet,
            mission_type=base.mission_type,
            faction=base.faction,
            tier=tier,
            ve_hr_min=ve_min,
            ve_hr_max=ve_max,
            difficulty=diff,
            note=base.note,
        )
    return merged


def _build_arbi_from_node(
    *,
    node_id: str,
    activation_ts: int,
    expiry_ts: int,
    source: str,
    overrides: dict[str, ArbiNodeMeta] | None = None,
    fallback_node_name: str = "",
    fallback_planet: str = "",
    fallback_mission: str = "",
    fallback_faction: str = "",
) -> Arbitration:
    meta = lookup_arbi_meta(node_id=node_id, node_name=fallback_node_name, overrides=overrides)
    if meta is not None:
        return Arbitration(
            id=f"arbi:{activation_ts}:{node_id or meta.node_id}",
            node_id=node_id or meta.node_id,
            node=meta.name,
            planet=meta.planet,
            mission_type=fallback_mission or meta.mission_type,
            faction=fallback_faction or meta.faction,
            tier=meta.tier,
            ve_hr_min=meta.ve_hr_min,
            ve_hr_max=meta.ve_hr_max,
            difficulty=meta.difficulty,
            note=meta.note,
            activation_ts=activation_ts,
            expiry_ts=expiry_ts,
            source=source,
        )

    mapped = DE_NODE_MAP.get(node_id)
    if mapped is not None:
        node_name, planet, faction, mission_type = mapped
    else:
        node_name = fallback_node_name or node_id or "Unknown"
        planet = fallback_planet
        faction = fallback_faction or "Unknown"
        mission_type = fallback_mission or "Unknown"

    ve_lo, ve_hi = DEFAULT_F_TIER_VE_HR
    return Arbitration(
        id=f"arbi:{activation_ts}:{node_id or node_name}",
        node_id=node_id,
        node=node_name,
        planet=planet,
        mission_type=mission_type,
        faction=faction,
        tier="F",
        ve_hr_min=ve_lo,
        ve_hr_max=ve_hi,
        difficulty="Off-Meta",
        note="Unranked mode; low VE/min compared to S/A Defense or Interception tiles",
        activation_ts=activation_ts,
        expiry_ts=expiry_ts,
        source=source,
    )


def parse_arbys_txt(
    text: str,
    *,
    now_ts: float | None = None,
    overrides: dict[str, ArbiNodeMeta] | None = None,
    upcoming_limit: int = 48,
) -> tuple[Arbitration | None, list[Arbitration]]:
    """Parse `browse.wf/arbys.txt` (`<unix_ts>,<NodeId>`).

    Returns `(current_arbi, upcoming_arbis)`.
    """
    now = time.time() if now_ts is None else now_ts
    current: Arbitration | None = None
    upcoming: list[Arbitration] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or "," not in line:
            continue
        ts_str, node_id = line.split(",", 1)
        try:
            start_ts = int(ts_str.strip())
        except ValueError:
            continue
        end_ts = start_ts + 3600
        if end_ts <= now:
            continue
        arbi = _build_arbi_from_node(
            node_id=node_id.strip(),
            activation_ts=start_ts,
            expiry_ts=end_ts,
            source="browse_wf",
            overrides=overrides,
        )
        if start_ts <= now < end_ts:
            current = arbi
        elif len(upcoming) < upcoming_limit:
            upcoming.append(arbi)
        else:
            break

    return current, upcoming


def parse_warframestat_arbitration(
    data: Any,
    *,
    now_ts: float | None = None,
    overrides: dict[str, ArbiNodeMeta] | None = None,
) -> Arbitration | None:
    """Parse fallback `https://api.warframestat.us/pc/arbitration` JSON."""
    if not isinstance(data, dict) or not data:
        return None
    now = time.time() if now_ts is None else now_ts
    expiry_ts = _parse_iso_timestamp(data.get("expiry"))
    if expiry_ts <= now:
        return None
    activation_ts = _parse_iso_timestamp(data.get("activation")) or (expiry_ts - 3600)
    raw_node = str(data.get("node") or data.get("nodeKey") or "")
    m = _NODE_SPLIT_RE.match(raw_node.strip())
    if m:
        node_name, planet = m.group("node").strip(), m.group("planet").strip()
    else:
        node_name, planet = raw_node.strip(), ""
    return _build_arbi_from_node(
        node_id=str(data.get("nodeKey") or ""),
        activation_ts=activation_ts,
        expiry_ts=expiry_ts,
        source="warframestat",
        overrides=overrides,
        fallback_node_name=node_name,
        fallback_planet=planet,
        fallback_mission=str(data.get("type") or ""),
        fallback_faction=str(data.get("enemy") or ""),
    )


# ---------------------------------------------------------------------------
# Invasions, Baro Ki'Teer, and Cycle Parsers
# ---------------------------------------------------------------------------


def _classify_invasion_reward(reward_obj: Any) -> tuple[str, str] | None:
    if not isinstance(reward_obj, dict):
        return None
    items: list[str] = []
    as_str = reward_obj.get("asString")
    if isinstance(as_str, str) and as_str.strip():
        items.append(as_str.strip())
    for entry in reward_obj.get("countedItems") or ():
        if isinstance(entry, dict) and entry.get("type"):
            items.append(str(entry["type"]))
    for entry in reward_obj.get("items") or ():
        if isinstance(entry, str):
            items.append(entry)

    haystack = " | ".join(items).lower()
    if "orokin catalyst" in haystack:
        return "catalyst", "Orokin Catalyst"
    if "orokin reactor" in haystack:
        return "reactor", "Orokin Reactor"
    if "exilus" in haystack:
        return "exilus", "Exilus Adapter"
    if "mutalist alad v nav" in haystack or "mutalist nav" in haystack:
        return "mutalist_nav", "Mutalist Alad V Nav Coordinate"
    if "forma" in haystack:
        return "forma", "Forma"
    return None


def parse_invasions_payload(data: Any, *, now_ts: float | None = None) -> list[RareInvasion]:
    """Extract active rare-reward invasions from `api.warframestat.us/pc/invasions`."""
    if not isinstance(data, list):
        return []
    now = time.time() if now_ts is None else now_ts
    results: list[RareInvasion] = []
    fallback_expiry = int(now + 48 * 3600)

    for entry in data:
        if not isinstance(entry, dict):
            continue
        if entry.get("completed") is True:
            continue
        inv_id = str(entry.get("id") or "").strip()
        if not inv_id:
            continue
        node = str(entry.get("node") or "Unknown").strip()
        completion = float(entry.get("completion") or 0.0)
        for side_key, side_label in (("attacker", "Attacker"), ("defender", "Defender")):
            side = entry.get(side_key)
            if not isinstance(side, dict):
                continue
            classified = _classify_invasion_reward(side.get("reward"))
            if classified is None:
                continue
            cat, label = classified
            results.append(
                RareInvasion(
                    id=f"{inv_id}:{cat}",
                    node=node,
                    reward_category=cat,
                    reward_label=label,
                    faction_side=side_label,
                    completion=completion,
                    expiry_ts=fallback_expiry,
                )
            )
    return results


def parse_baro_payload(data: Any) -> BaroState | None:
    if not isinstance(data, dict) or not data:
        return None
    baro_id = str(data.get("id") or "").strip()
    if not baro_id:
        return None
    activation_ts = _parse_iso_timestamp(data.get("activation"))
    expiry_ts = _parse_iso_timestamp(data.get("expiry"))
    location = str(data.get("location") or "Relay").strip()
    active = bool(data.get("active", False))
    inventory = data.get("inventory") or []
    return BaroState(
        id=baro_id,
        location=location,
        active=active,
        activation_ts=activation_ts,
        expiry_ts=expiry_ts,
        item_count=len(inventory) if isinstance(inventory, list) else 0,
    )


def parse_cycle_payload(world: str, data: Any, *, now_ts: float | None = None) -> CycleState | None:
    if not isinstance(data, dict) or not data:
        return None
    now = time.time() if now_ts is None else now_ts
    expiry_ts = _parse_iso_timestamp(data.get("expiry"))
    if expiry_ts <= now:
        return None
    cycle_id = str(data.get("id") or f"{world}:{expiry_ts}").strip()
    state = str(data.get("state") or data.get("active") or "").strip().lower()
    if not state:
        return None
    return CycleState(world=world, cycle_id=cycle_id, state=state, expiry_ts=expiry_ts)


def build_extra_events(
    *,
    arbitration: Arbitration | None,
    invasions: list[RareInvasion],
    baro: BaroState | None,
    cycles: dict[str, CycleState],
    now_ts: float | None = None,
) -> list[ExtraAlertEvent]:
    """Convert cached non-fissure snapshots into deduplicatable alert events."""
    now = time.time() if now_ts is None else now_ts
    events: list[ExtraAlertEvent] = []

    if arbitration is not None and arbitration.expiry_ts > now:
        color = ARBI_TIER_COLORS.get(arbitration.tier, 0x8F5CFF)
        note_line = f"\n-# Tip: {arbitration.note}" if arbitration.note else ""
        events.append(
            ExtraAlertEvent(
                kind="arbitration",
                key=f"arbi:{arbitration.id}",
                title=f"[{arbitration.tier}-Tier] Arbitration — {arbitration.mission_type}",
                body=(
                    f"**{arbitration.location_display}** • {arbitration.faction} • "
                    f"Difficulty: `{arbitration.difficulty}`\n"
                    f"Est. Yield: **{arbitration.ve_min_low:.1f}–{arbitration.ve_min_high:.1f} VE/min** "
                    f"({arbitration.ve_hr_min}–{arbitration.ve_hr_max} VE/hr) • Ends <t:{arbitration.expiry_ts}:R>"
                    f"{note_line}"
                ),
                accent_color=color,
                expiry_ts=arbitration.expiry_ts,
                payload=arbitration,
            )
        )

    for inv in invasions:
        events.append(
            ExtraAlertEvent(
                kind="invasion",
                key=f"inv:{inv.id}",
                title=f"Rare Invasion — {inv.reward_label}",
                body=f"**{inv.node}** ({inv.faction_side} reward) • Progress: `{inv.completion:.1f}%`",
                accent_color=0x3498DB,
                expiry_ts=inv.expiry_ts,
                payload=inv,
            )
        )

    if baro is not None and baro.active and baro.expiry_ts > now:
        events.append(
            ExtraAlertEvent(
                kind="baro_arrive",
                key=f"baro:arrive:{baro.id}",
                title="Baro Ki'Teer Has Arrived!",
                body=f"Location: **{baro.location}** • `{baro.item_count}` items • Leaves <t:{baro.expiry_ts}:R>",
                accent_color=0xF1C40F,
                expiry_ts=baro.expiry_ts,
                payload=baro,
            )
        )
        events.append(
            ExtraAlertEvent(
                kind="baro_depart",
                key=f"baro:depart:{baro.id}",
                title="Baro Ki'Teer Leaving Soon!",
                body=f"Location: **{baro.location}** • Leaves <t:{baro.expiry_ts}:R> (<t:{baro.expiry_ts}:t>)",
                accent_color=0xE67E22,
                expiry_ts=baro.expiry_ts,
                payload=baro,
            )
        )

    for world, cy in cycles.items():
        if cy.expiry_ts <= now:
            continue
        if world == "cetus":
            if cy.state == "day":
                events.append(
                    ExtraAlertEvent(
                        kind="cycle",
                        key=f"cycle:cetus:{cy.cycle_id}:day",
                        title="Plains of Eidolon — Day Now",
                        body=f"Ends <t:{cy.expiry_ts}:R>",
                        accent_color=0x1ABC9C,
                        expiry_ts=cy.expiry_ts,
                        payload=cy,
                    )
                )
                events.append(
                    ExtraAlertEvent(
                        kind="cycle_lead",
                        key=f"cycle:cetus:{cy.cycle_id}:night_lead",
                        title="Plains of Eidolon — Night Soon",
                        body=f"Night begins <t:{cy.expiry_ts}:R> (<t:{cy.expiry_ts}:t>)",
                        accent_color=0x1ABC9C,
                        expiry_ts=cy.expiry_ts,
                        payload=cy,
                    )
                )
                continue
            title = "Plains of Eidolon — Night Now"
            body = f"Ends <t:{cy.expiry_ts}:R>"
        elif world == "cambion":
            title = f"Cambion Drift — {cy.state.title()} Cycle"
            body = f"Ends <t:{cy.expiry_ts}:R>"
        elif world == "vallis":
            title = f"Orb Vallis — {cy.state.title()} Cycle"
            body = f"Ends <t:{cy.expiry_ts}:R>"
        else:
            title = f"Duviri Spiral — {cy.state.title()}"
            body = f"Ends <t:{cy.expiry_ts}:R>"
        events.append(
            ExtraAlertEvent(
                kind="cycle",
                key=f"cycle:{world}:{cy.cycle_id}:{cy.state}",
                title=title,
                body=body,
                accent_color=0x1ABC9C,
                expiry_ts=cy.expiry_ts,
                payload=cy,
            )
        )

    return events


# ---------------------------------------------------------------------------
# ExtrasPoller (Shared Session, ETag Caching, 24h Meta & 6h Schedule Cache)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ExtrasPollerStats:
    total_fetches: int = 0
    hits_304: int = 0
    meta_refreshes: int = 0
    last_arbi_source: str = "none"
    last_meta_refresh_ts: float = 0.0
    last_schedule_refresh_ts: float = 0.0
    last_error_category: str | None = None


class ExtrasPoller:
    """Fetches non-fissure Warframe feeds strictly on demand when subscribed."""

    def __init__(self, *, session: aiohttp.ClientSession | None = None) -> None:
        self._session = session
        self._owns_session = session is None
        self._etags: dict[str, str] = {}
        self.stats = ExtrasPollerStats()

        self.meta_overrides: dict[str, ArbiNodeMeta] = dict(ARBI_NODE_META)
        self.current_arbi: Arbitration | None = None
        self.upcoming_arbis: list[Arbitration] = []
        self.invasions: list[RareInvasion] = []
        self.baro: BaroState | None = None
        self.cycles: dict[str, CycleState] = {}

        self._raw_tiers: dict[str, str] = {}
        self._raw_guide: dict[str, dict[str, Any]] = {}
        self._raw_arbys_txt: str = ""

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=REQUEST_TIMEOUT,
                headers={"User-Agent": USER_AGENT},
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _get(self, url: str, *, as_json: bool = True, force: bool = False) -> tuple[int, Any]:
        session = await self._ensure_session()
        headers: dict[str, str] = {}
        if not force and url in self._etags:
            headers["If-None-Match"] = self._etags[url]
        self.stats.total_fetches += 1
        async with session.get(url, headers=headers) as resp:
            if resp.status == 304:
                self.stats.hits_304 += 1
                return 304, None
            if resp.status >= 400:
                return resp.status, None
            etag = resp.headers.get("ETag")
            if etag:
                self._etags[url] = etag
            if as_json:
                return resp.status, await resp.json(content_type=None)
            return resp.status, await resp.text(encoding="utf-8", errors="replace")

    async def refresh_arbi_metadata(self, *, force: bool = False) -> None:
        now = time.time()
        if not force and self.stats.last_meta_refresh_ts > 0:
            if now - self.stats.last_meta_refresh_ts < META_REFRESH_INTERVAL:
                return
        changed = False
        try:
            status, js_text = await self._get(ARBY_TIERS_JS_URL, as_json=False, force=force)
            if status == 200 and isinstance(js_text, str):
                parsed = parse_arby_tiers_js(js_text)
                if parsed:
                    self._raw_tiers = parsed
                    changed = True
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            self.stats.last_error_category = f"arby_tiers_{type(exc).__name__}"

        try:
            status, html = await self._get(ARBI_GUIDE_URL, as_json=False, force=force)
            if status == 200 and isinstance(html, str):
                parsed = parse_arbi_guide_html(html)
                if parsed:
                    self._raw_guide = parsed
                    changed = True
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            self.stats.last_error_category = f"arbi_guide_{type(exc).__name__}"

        self.stats.last_meta_refresh_ts = now
        if changed:
            self.meta_overrides = merge_arbi_metadata(self._raw_tiers, self._raw_guide)
            self.stats.meta_refreshes += 1

    async def refresh_arbitration(self, *, force: bool = False) -> Arbitration | None:
        await self.refresh_arbi_metadata(force=force)
        now = time.time()
        need_schedule = (
            force
            or not self._raw_arbys_txt
            or now - self.stats.last_schedule_refresh_ts >= SCHEDULE_REFRESH_INTERVAL
            or self.current_arbi is None
            or self.current_arbi.expiry_ts <= now
        )
        if need_schedule:
            try:
                status, txt = await self._get(ARBYS_TXT_URL, as_json=False, force=force)
                if status == 200 and isinstance(txt, str):
                    self._raw_arbys_txt = txt
                    self.stats.last_schedule_refresh_ts = now
                elif status == 304:
                    self.stats.last_schedule_refresh_ts = now
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                self.stats.last_error_category = f"arbys_txt_{type(exc).__name__}"

        if self._raw_arbys_txt:
            current, upcoming = parse_arbys_txt(
                self._raw_arbys_txt,
                now_ts=now,
                overrides=self.meta_overrides,
            )
            self.upcoming_arbis = upcoming
            if current is not None:
                self.current_arbi = current
                self.stats.last_arbi_source = "browse_wf"
                return current

        # Fallback to warframestat.us/pc/arbitration
        try:
            status, payload = await self._get(WFSTAT_ARBI_URL, as_json=True, force=force)
            if status == 200 and payload is not None:
                arbi = parse_warframestat_arbitration(
                    payload,
                    now_ts=now,
                    overrides=self.meta_overrides,
                )
                if arbi is not None:
                    self.current_arbi = arbi
                    self.stats.last_arbi_source = "warframestat"
                    return arbi
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            self.stats.last_error_category = f"arbi_fb_{type(exc).__name__}"
        return self.current_arbi

    async def poll_needed(self, needed_sources: set[str], *, force: bool = False) -> list[ExtraAlertEvent]:
        """Poll only the requested non-fissure sources and return current alert events."""
        if not needed_sources:
            return []

        now = time.time()
        if "arbitration" in needed_sources:
            await self.refresh_arbitration(force=force)

        if "invasions" in needed_sources:
            try:
                status, data = await self._get(WFSTAT_INVASIONS_URL, as_json=True, force=force)
                if status == 200 and data is not None:
                    self.invasions = parse_invasions_payload(data, now_ts=now)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                self.stats.last_error_category = f"invasions_{type(exc).__name__}"

        if "baro" in needed_sources:
            try:
                status, data = await self._get(WFSTAT_BARO_URL, as_json=True, force=force)
                if status == 200 and data is not None:
                    self.baro = parse_baro_payload(data)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                self.stats.last_error_category = f"baro_{type(exc).__name__}"

        for world in ("cetus", "cambion", "vallis", "duviri"):
            if world not in needed_sources:
                continue
            try:
                status, data = await self._get(WFSTAT_CYCLE_URLS[world], as_json=True, force=force)
                if status == 200 and data is not None:
                    cy = parse_cycle_payload(world, data, now_ts=now)
                    if cy is not None:
                        self.cycles[world] = cy
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                self.stats.last_error_category = f"{world}_{type(exc).__name__}"

        return build_extra_events(
            arbitration=self.current_arbi if "arbitration" in needed_sources else None,
            invasions=self.invasions if "invasions" in needed_sources else [],
            baro=self.baro if "baro" in needed_sources else None,
            cycles={w: c for w, c in self.cycles.items() if w in needed_sources},
            now_ts=now,
        )
