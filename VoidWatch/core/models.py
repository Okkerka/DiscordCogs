"""Domain models, rule validation, quiet hours, and bounded share-code encoding."""

from __future__ import annotations

import base64
import binascii
import json
import secrets
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .arbi_data import ARBI_TIERS, CAMBION_STATES, DUVIRI_STATES, INVASION_REWARD_LABELS, VALLIS_STATES
from .config_schema import DEFAULT_MIN_REMAINING_MINUTES, SCHEMA_VERSION
from .worldstate_data import (
    MISSION_TYPES,
    MODE_SHORT_LABELS,
    MODES,
    TIERS,
)

SHARE_CODE_PREFIX = "VW1:"
MAX_SHARE_CODE_CHARS = 4096
MAX_DECOMPRESSED_BYTES = 16384
MAX_RULE_NAME_LEN = 40
MAX_LOCATIONS_PER_RULE = 10
MAX_LOCATION_LEN = 40
MAX_EXCLUDE_MISSIONS = 25

_VALID_MODES = frozenset(MODES)
_VALID_TIERS_LOWER = {t.lower(): t for t in TIERS}
_VALID_MISSIONS_LOWER = {m.lower(): m for m in MISSION_TYPES}


def normalize_mode(value: str) -> str | None:
    cleaned = value.strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {
        "sp": "steel_path",
        "steelpath": "steel_path",
        "hard": "steel_path",
        "rj": "void_storm",
        "railjack": "void_storm",
        "storm": "void_storm",
        "voidstorm": "void_storm",
        "star_chart": "normal",
        "starchart": "normal",
    }
    cleaned = aliases.get(cleaned, cleaned)
    return cleaned if cleaned in _VALID_MODES else None


def normalize_tier(value: str) -> str | None:
    return _VALID_TIERS_LOWER.get(value.strip().lower())


def normalize_mission(value: str) -> str | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    canonical = _VALID_MISSIONS_LOWER.get(cleaned.lower())
    return canonical


@dataclass(frozen=True, slots=True)
class Fissure:
    """Normalized active Void Fissure or Railjack Void Storm."""

    id: str
    node: str
    planet: str
    mission_type: str
    tier: str
    enemy: str
    mode: str  # "normal" | "steel_path" | "void_storm"
    expiry_ts: int
    activation_ts: int = 0
    source: str = "warframestat"

    @property
    def location_display(self) -> str:
        if self.planet and self.planet.lower() not in self.node.lower():
            return f"{self.node} ({self.planet})"
        return self.node

    @property
    def mode_short(self) -> str:
        return MODE_SHORT_LABELS.get(self.mode, self.mode)

    @property
    def mode_label(self) -> str:
        if self.mode == "steel_path":
            return "Steel Path"
        if self.mode == "void_storm":
            return "Void Storm"
        return "Normal"

    def remaining_seconds(self, now_ts: float | None = None) -> float:
        now = time.time() if now_ts is None else now_ts
        return max(0.0, self.expiry_ts - now)

    def remaining_minutes(self, now_ts: float | None = None) -> float:
        return self.remaining_seconds(now_ts) / 60.0

    def is_expired(self, now_ts: float | None = None) -> bool:
        now = time.time() if now_ts is None else now_ts
        return self.expiry_ts <= now


@dataclass(frozen=True, slots=True)
class AlertRule:
    """Independent fissure alert rule owned by a user."""

    id: str
    name: str
    modes: tuple[str, ...] = ()  # empty = Any mode
    tiers: tuple[str, ...] = ()  # empty = Any tier
    missions: tuple[str, ...] = ()  # empty = Any mission
    exclude_missions: tuple[str, ...] = ()
    locations: tuple[str, ...] = ()  # case-insensitive substrings against node/planet
    min_remaining_minutes: int = DEFAULT_MIN_REMAINING_MINUTES
    cooldown_minutes: int = 0
    enabled: bool = True

    @classmethod
    def new_id(cls) -> str:
        return secrets.token_hex(4)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, assign_new_id: bool = False) -> "AlertRule":
        if not isinstance(raw, dict):
            raise ValueError("Rule entry must be an object.")

        rule_id = cls.new_id() if assign_new_id else str(raw.get("id") or cls.new_id())[:16]
        name = str(raw.get("name") or "Alert Rule").strip()[:MAX_RULE_NAME_LEN]
        if not name:
            name = "Alert Rule"

        modes_out: list[str] = []
        for item in raw.get("modes") or ():
            if not isinstance(item, str):
                continue
            norm = normalize_mode(item)
            if norm and norm not in modes_out:
                modes_out.append(norm)

        tiers_out: list[str] = []
        for item in raw.get("tiers") or ():
            if not isinstance(item, str):
                continue
            norm = normalize_tier(item)
            if norm and norm not in tiers_out:
                tiers_out.append(norm)

        missions_out: list[str] = []
        for item in raw.get("missions") or ():
            if not isinstance(item, str):
                continue
            norm = normalize_mission(item) or item.strip()[:MAX_LOCATION_LEN]
            if norm and norm not in missions_out:
                missions_out.append(norm)

        excludes_out: list[str] = []
        for item in (raw.get("exclude_missions") or ())[:MAX_EXCLUDE_MISSIONS]:
            if not isinstance(item, str):
                continue
            norm = normalize_mission(item) or item.strip()[:MAX_LOCATION_LEN]
            if norm and norm not in excludes_out:
                excludes_out.append(norm)

        locations_out: list[str] = []
        for item in (raw.get("locations") or ())[:MAX_LOCATIONS_PER_RULE]:
            if not isinstance(item, str):
                continue
            cleaned = item.strip()[:MAX_LOCATION_LEN]
            if cleaned and cleaned.lower() not in {x.lower() for x in locations_out}:
                locations_out.append(cleaned)

        try:
            min_rem = int(raw.get("min_remaining_minutes", DEFAULT_MIN_REMAINING_MINUTES))
        except (TypeError, ValueError):
            min_rem = DEFAULT_MIN_REMAINING_MINUTES
        min_rem = max(0, min(180, min_rem))

        try:
            cooldown = int(raw.get("cooldown_minutes", 0))
        except (TypeError, ValueError):
            cooldown = 0
        cooldown = max(0, min(1440, cooldown))

        enabled = bool(raw.get("enabled", True))

        return cls(
            id=rule_id,
            name=name,
            modes=tuple(modes_out),
            tiers=tuple(tiers_out),
            missions=tuple(missions_out),
            exclude_missions=tuple(excludes_out),
            locations=tuple(locations_out),
            min_remaining_minutes=min_rem,
            cooldown_minutes=cooldown,
            enabled=enabled,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "modes": list(self.modes),
            "tiers": list(self.tiers),
            "missions": list(self.missions),
            "exclude_missions": list(self.exclude_missions),
            "locations": list(self.locations),
            "min_remaining_minutes": self.min_remaining_minutes,
            "cooldown_minutes": self.cooldown_minutes,
            "enabled": self.enabled,
        }

    def to_share_dict(self) -> dict[str, Any]:
        """Compact representation omitting local rule ID."""
        data = self.to_dict()
        data.pop("id", None)
        return data

    def matches_fissure(self, fissure: Fissure, *, now_ts: float | None = None, ignore_time: bool = False) -> bool:
        if not self.enabled:
            return False
        if self.modes and fissure.mode not in self.modes:
            return False
        if self.tiers and fissure.tier.lower() not in {t.lower() for t in self.tiers}:
            return False

        mission_lower = fissure.mission_type.lower()
        if self.missions and mission_lower not in {m.lower() for m in self.missions}:
            return False
        if self.exclude_missions and mission_lower in {m.lower() for m in self.exclude_missions}:
            return False

        if self.locations:
            haystack = f"{fissure.node} {fissure.planet}".lower()
            if not any(loc.lower() in haystack for loc in self.locations):
                return False

        if not ignore_time and self.min_remaining_minutes > 0:
            if fissure.remaining_minutes(now_ts) < self.min_remaining_minutes:
                return False

        return True

    def summary(self) -> str:
        status = "ON" if self.enabled else "OFF"
        mode_part = ", ".join(MODE_SHORT_LABELS.get(m, m) for m in self.modes) if self.modes else "Any Mode"
        tier_part = "/".join(self.tiers) if self.tiers else "Any Tier"
        mission_part = ", ".join(self.missions[:3]) if self.missions else "Any Mission"
        if len(self.missions) > 3:
            mission_part += f" +{len(self.missions) - 3}"
        extras: list[str] = []
        if self.exclude_missions:
            exc = ", ".join(self.exclude_missions[:2])
            if len(self.exclude_missions) > 2:
                exc += f" +{len(self.exclude_missions) - 2}"
            extras.append(f"excl: {exc}")
        if self.locations:
            locs = ", ".join(self.locations[:2])
            if len(self.locations) > 2:
                locs += f" +{len(self.locations) - 2}"
            extras.append(f"at: {locs}")
        if self.min_remaining_minutes > 0:
            extras.append(f">={self.min_remaining_minutes}m")
        if self.cooldown_minutes > 0:
            extras.append(f"cd:{self.cooldown_minutes}m")
        suffix = f" ({'; '.join(extras)})" if extras else ""
        return f"[{status}] **{self.name}** — {mode_part} | {tier_part} | {mission_part}{suffix}"


@dataclass(frozen=True, slots=True)
class QuietHours:
    """Per-user Do Not Disturb time window evaluated in memory."""

    enabled: bool = False
    start_hour: int = 23
    start_minute: int = 0
    end_hour: int = 7
    end_minute: int = 0
    utc_offset_minutes: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "QuietHours":
        if not isinstance(raw, dict):
            return cls()
        return cls(
            enabled=bool(raw.get("enabled", False)),
            start_hour=max(0, min(23, int(raw.get("start_hour", 23)))),
            start_minute=max(0, min(59, int(raw.get("start_minute", 0)))),
            end_hour=max(0, min(23, int(raw.get("end_hour", 7)))),
            end_minute=max(0, min(59, int(raw.get("end_minute", 0)))),
            utc_offset_minutes=max(-720, min(840, int(raw.get("utc_offset_minutes", 0)))),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "start_hour": self.start_hour,
            "start_minute": self.start_minute,
            "end_hour": self.end_hour,
            "end_minute": self.end_minute,
            "utc_offset_minutes": self.utc_offset_minutes,
        }

    def is_quiet(self, now_ts: float | None = None) -> bool:
        if not self.enabled:
            return False
        now = time.time() if now_ts is None else now_ts
        tz = timezone(timedelta(minutes=self.utc_offset_minutes))
        local = datetime.fromtimestamp(now, tz=tz)
        current = local.hour * 60 + local.minute
        start = self.start_hour * 60 + self.start_minute
        end = self.end_hour * 60 + self.end_minute
        if start == end:
            return False
        if start < end:
            return start <= current < end
        # Wraps past midnight (e.g., 23:00 -> 07:00)
        return current >= start or current < end

    def format_window(self) -> str:
        if not self.enabled:
            return "Off"
        sign = "+" if self.utc_offset_minutes >= 0 else "-"
        off_abs = abs(self.utc_offset_minutes)
        oh, om = divmod(off_abs, 60)
        off_str = f"UTC{sign}{oh}" if om == 0 else f"UTC{sign}{oh}:{om:02d}"
        return f"{self.start_hour:02d}:{self.start_minute:02d}–{self.end_hour:02d}:{self.end_minute:02d} ({off_str})"


@dataclass(frozen=True, slots=True)
class SuppressedMatch:
    """Fissure match suppressed temporarily by Quiet Hours or Snooze (for recap)."""

    fissure: Fissure
    rule_names: tuple[str, ...]
    reason: str  # "quiet_hours" | "snoozed"
    suppressed_at: int


@dataclass(frozen=True, slots=True)
class Arbitration:
    """Normalized active or upcoming Arbitration mission."""

    id: str
    node_id: str
    node: str
    planet: str
    mission_type: str
    faction: str
    tier: str  # "S" | "A" | "B" | "C" | "D" | "F"
    ve_hr_min: int
    ve_hr_max: int
    difficulty: str
    note: str
    activation_ts: int
    expiry_ts: int
    source: str = "browse_wf"

    @property
    def ve_min_low(self) -> float:
        return self.ve_hr_min / 60.0

    @property
    def ve_min_high(self) -> float:
        return self.ve_hr_max / 60.0

    @property
    def ve_min_mid(self) -> float:
        return (self.ve_hr_min + self.ve_hr_max) / 120.0

    @property
    def location_display(self) -> str:
        if self.planet and self.planet.lower() not in self.node.lower():
            return f"{self.node} ({self.planet})"
        return self.node


@dataclass(frozen=True, slots=True)
class RareInvasion:
    """Active invasion offering a high-value reward."""

    id: str
    node: str
    reward_category: str  # catalyst | reactor | forma | exilus | mutalist_nav
    reward_label: str
    faction_side: str  # "Attacker" | "Defender"
    completion: float
    expiry_ts: int


@dataclass(frozen=True, slots=True)
class BaroState:
    """Current or upcoming Baro Ki'Teer visit."""

    id: str
    location: str
    active: bool
    activation_ts: int
    expiry_ts: int
    item_count: int = 0


@dataclass(frozen=True, slots=True)
class CycleState:
    """Current state of an open-world or Duviri cycle."""

    world: str  # "cetus" | "cambion" | "vallis" | "duviri"
    cycle_id: str
    state: str
    expiry_ts: int


@dataclass(frozen=True, slots=True)
class ExtraAlertEvent:
    """Normalized non-fissure alert event routed through the DM dispatcher."""

    kind: str  # "arbitration" | "invasion" | "baro_arrive" | "baro_depart" | "cycle" | "cycle_lead"
    key: str
    title: str
    body: str
    accent_color: int
    expiry_ts: int
    payload: Any = None


@dataclass(frozen=True, slots=True)
class ArbitrationPrefs:
    """Per-user Arbitration alert preferences."""

    enabled: bool = False
    tiers: tuple[str, ...] = ("S", "A")
    min_ve_per_min: float = 0.0
    missions: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ArbitrationPrefs":
        if not isinstance(raw, dict):
            return cls()
        tiers = tuple(
            t.upper() for t in (raw.get("tiers") or ()) if isinstance(t, str) and t.upper() in ARBI_TIERS
        )
        try:
            min_ve = max(0.0, min(50.0, float(raw.get("min_ve_per_min", 0.0))))
        except (TypeError, ValueError):
            min_ve = 0.0
        missions = tuple(
            m.strip()[:40] for m in (raw.get("missions") or ()) if isinstance(m, str) and m.strip()
        )
        return cls(
            enabled=bool(raw.get("enabled", False)),
            tiers=tiers,
            min_ve_per_min=min_ve,
            missions=missions,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "tiers": list(self.tiers),
            "min_ve_per_min": self.min_ve_per_min,
            "missions": list(self.missions),
        }

    def matches(self, arbi: Arbitration) -> bool:
        if not self.enabled:
            return False
        if self.tiers and arbi.tier.upper() not in self.tiers:
            return False
        if self.min_ve_per_min > 0 and arbi.ve_min_high < self.min_ve_per_min:
            return False
        if self.missions and arbi.mission_type.lower() not in {m.lower() for m in self.missions}:
            return False
        return True


@dataclass(frozen=True, slots=True)
class InvasionPrefs:
    """Per-user rare invasion alert preferences."""

    enabled: bool = False
    rewards: tuple[str, ...] = ("catalyst", "reactor", "forma", "exilus")

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "InvasionPrefs":
        if not isinstance(raw, dict):
            return cls()
        rewards = tuple(
            r for r in (raw.get("rewards") or ()) if isinstance(r, str) and r in INVASION_REWARD_LABELS
        )
        return cls(enabled=bool(raw.get("enabled", False)), rewards=rewards)

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "rewards": list(self.rewards)}


@dataclass(frozen=True, slots=True)
class BaroPrefs:
    """Per-user Baro Ki'Teer alert preferences."""

    enabled: bool = False
    before_departure_hours: int = 2

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "BaroPrefs":
        if not isinstance(raw, dict):
            return cls()
        try:
            hours = max(0, min(24, int(raw.get("before_departure_hours", 2))))
        except (TypeError, ValueError):
            hours = 2
        return cls(enabled=bool(raw.get("enabled", False)), before_departure_hours=hours)

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "before_departure_hours": self.before_departure_hours}


@dataclass(frozen=True, slots=True)
class CyclePrefs:
    """Per-user open-world & Duviri cycle alert preferences."""

    enabled: bool = False
    cetus_night_lead_minutes: int = 5
    cetus_night: bool = False
    cetus_day: bool = False
    cambion_states: tuple[str, ...] = ()
    vallis_states: tuple[str, ...] = ()
    duviri_states: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "CyclePrefs":
        if not isinstance(raw, dict):
            return cls()
        try:
            lead = max(0, min(30, int(raw.get("cetus_night_lead_minutes", 5))))
        except (TypeError, ValueError):
            lead = 5
        cambion = tuple(s.lower() for s in (raw.get("cambion_states") or ()) if isinstance(s, str) and s.lower() in CAMBION_STATES)
        vallis = tuple(s.lower() for s in (raw.get("vallis_states") or ()) if isinstance(s, str) and s.lower() in VALLIS_STATES)
        duviri = tuple(s.lower() for s in (raw.get("duviri_states") or ()) if isinstance(s, str) and s.lower() in DUVIRI_STATES)
        return cls(
            enabled=bool(raw.get("enabled", False)),
            cetus_night_lead_minutes=lead,
            cetus_night=bool(raw.get("cetus_night", False)),
            cetus_day=bool(raw.get("cetus_day", False)),
            cambion_states=cambion,
            vallis_states=vallis,
            duviri_states=duviri,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "cetus_night_lead_minutes": self.cetus_night_lead_minutes,
            "cetus_night": self.cetus_night,
            "cetus_day": self.cetus_day,
            "cambion_states": list(self.cambion_states),
            "vallis_states": list(self.vallis_states),
            "duviri_states": list(self.duviri_states),
        }


@dataclass(frozen=True, slots=True)
class ExtraAlertPrefs:
    """Bundle of non-fissure Warframe world alert preferences."""

    arbitration: ArbitrationPrefs = field(default_factory=ArbitrationPrefs)
    invasions: InvasionPrefs = field(default_factory=InvasionPrefs)
    baro: BaroPrefs = field(default_factory=BaroPrefs)
    cycles: CyclePrefs = field(default_factory=CyclePrefs)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ExtraAlertPrefs":
        if not isinstance(raw, dict):
            return cls()
        return cls(
            arbitration=ArbitrationPrefs.from_dict(raw.get("arbitration")),
            invasions=InvasionPrefs.from_dict(raw.get("invasions")),
            baro=BaroPrefs.from_dict(raw.get("baro")),
            cycles=CyclePrefs.from_dict(raw.get("cycles")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "arbitration": self.arbitration.to_dict(),
            "invasions": self.invasions.to_dict(),
            "baro": self.baro.to_dict(),
            "cycles": self.cycles.to_dict(),
        }

    def needed_sources(self) -> set[str]:
        sources: set[str] = set()
        if self.arbitration.enabled:
            sources.add("arbitration")
        if self.invasions.enabled and self.invasions.rewards:
            sources.add("invasions")
        if self.baro.enabled:
            sources.add("baro")
        if self.cycles.enabled:
            if self.cycles.cetus_night or self.cycles.cetus_day:
                sources.add("cetus")
            if self.cycles.cambion_states:
                sources.add("cambion")
            if self.cycles.vallis_states:
                sources.add("vallis")
            if self.cycles.duviri_states:
                sources.add("duviri")
        return sources

    def any_enabled(self) -> bool:
        return bool(self.needed_sources())


@dataclass(slots=True)
class UserSettings:
    """In-memory representation of a user's persisted VoidWatch settings."""

    user_id: int
    rules: list[AlertRule] = field(default_factory=list)
    paused: bool = False
    dm_paused: bool = False
    dm_failures: int = 0
    snooze_until: int = 0
    rule_mutes: dict[str, int] = field(default_factory=dict)
    dm_style: str = "detailed"  # "detailed" | "compact"
    quiet_hours: QuietHours = field(default_factory=QuietHours)
    extras: ExtraAlertPrefs = field(default_factory=ExtraAlertPrefs)
    last_seen_eligible: int = 0
    first_alert_tested: bool = False

    def has_enabled_rules(self) -> bool:
        return any(r.enabled for r in self.rules)

    def has_any_subscription(self) -> bool:
        return self.has_enabled_rules() or self.extras.any_enabled()

    def is_rule_muted(self, rule_id: str, now_ts: float | None = None) -> bool:
        now = time.time() if now_ts is None else now_ts
        until = self.rule_mutes.get(rule_id, 0)
        return until > now

    def is_alerting_active(self, now_ts: float | None = None) -> bool:
        now = time.time() if now_ts is None else now_ts
        if self.paused or self.dm_paused:
            return False
        if self.snooze_until > now:
            return False
        return self.has_any_subscription()

    @classmethod
    def from_config(cls, user_id: int, raw: dict[str, Any]) -> "UserSettings":
        rules: list[AlertRule] = []
        for item in raw.get("rules") or ():
            try:
                rules.append(AlertRule.from_dict(item))
            except ValueError:
                continue
        style = str(raw.get("dm_style") or "detailed")
        if style not in ("detailed", "compact"):
            style = "detailed"
        raw_mutes = raw.get("rule_mutes") or {}
        rule_mutes: dict[str, int] = {}
        if isinstance(raw_mutes, dict):
            for k, v in raw_mutes.items():
                try:
                    rule_mutes[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue
        return cls(
            user_id=user_id,
            rules=rules,
            paused=bool(raw.get("paused", False)),
            dm_paused=bool(raw.get("dm_paused", False)),
            dm_failures=max(0, int(raw.get("dm_failures", 0) or 0)),
            snooze_until=max(0, int(raw.get("snooze_until", 0) or 0)),
            rule_mutes=rule_mutes,
            dm_style=style,
            quiet_hours=QuietHours.from_dict(raw.get("quiet_hours")),
            extras=ExtraAlertPrefs.from_dict(raw.get("extras")),
            last_seen_eligible=max(0, int(raw.get("last_seen_eligible", 0) or 0)),
            first_alert_tested=bool(raw.get("first_alert_tested", False)),
        )

    def to_config(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "rules": [r.to_dict() for r in self.rules],
            "paused": self.paused,
            "dm_paused": self.dm_paused,
            "dm_failures": self.dm_failures,
            "snooze_until": self.snooze_until,
            "rule_mutes": dict(self.rule_mutes),
            "dm_style": self.dm_style,
            "quiet_hours": self.quiet_hours.to_dict(),
            "extras": self.extras.to_dict(),
            "last_seen_eligible": self.last_seen_eligible,
            "first_alert_tested": self.first_alert_tested,
        }


def encode_rules_code(rules: list[AlertRule]) -> str:
    """Encode rules into a compact shareable `VW1:` string."""
    payload = {"v": 1, "r": [r.to_share_dict() for r in rules]}
    raw_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    compressed = zlib.compress(raw_bytes, level=9)
    token = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
    code = f"{SHARE_CODE_PREFIX}{token}"
    if len(code) > MAX_SHARE_CODE_CHARS:
        raise ValueError("Encoded share code exceeds maximum size.")
    return code


def decode_rules_code(code: str, *, max_rules: int = 25) -> list[AlertRule]:
    """Decode and strictly validate a `VW1:` rule share code (bomb-safe)."""
    cleaned = code.strip()
    if not cleaned.startswith(SHARE_CODE_PREFIX):
        raise ValueError("Share code must start with 'VW1:'.")
    if len(cleaned) > MAX_SHARE_CODE_CHARS:
        raise ValueError("Share code is too long.")

    body = cleaned[len(SHARE_CODE_PREFIX):]
    if not body:
        raise ValueError("Share code is empty.")

    padding = "=" * (-len(body) % 4)
    try:
        compressed = base64.urlsafe_b64decode(body + padding)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Share code contains invalid base64 data.") from exc

    decompressor = zlib.decompressobj()
    try:
        raw_bytes = decompressor.decompress(compressed, MAX_DECOMPRESSED_BYTES + 1)
    except zlib.error as exc:
        raise ValueError("Share code could not be decompressed.") from exc

    if len(raw_bytes) > MAX_DECOMPRESSED_BYTES or decompressor.unconsumed_tail:
        raise ValueError("Share code expands beyond the allowed size limit.")

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Share code contains invalid JSON.") from exc

    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise ValueError("Unsupported share code version.")

    raw_rules = payload.get("r")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise ValueError("Share code contains no rules.")
    if len(raw_rules) > max_rules:
        raise ValueError(f"Share code contains more than {max_rules} rules.")

    return [AlertRule.from_dict(item, assign_new_id=True) for item in raw_rules]


def parse_offset_string(raw: str) -> int:
    """Parse timezone offset strings like '+1', '-5', '+05:30', 'UTC+2', or '0' into minutes."""
    s = raw.strip().upper().removeprefix("UTC").removeprefix("GMT").strip()
    if not s or s == "Z":
        return 0
    sign = 1
    if s[0] == "-":
        sign = -1
        s = s[1:]
    elif s[0] == "+":
        s = s[1:]
    if ":" in s:
        h_str, m_str = s.split(":", 1)
        hours, mins = int(h_str), int(m_str)
    else:
        hours, mins = int(s), 0
    if not (0 <= mins < 60):
        raise ValueError("Offset minutes must be between 0 and 59.")
    total = sign * (hours * 60 + mins)
    if not (-720 <= total <= 840):
        raise ValueError("UTC offset must be between -12:00 and +14:00.")
    return total


def parse_hhmm(raw: str) -> tuple[int, int]:
    """Parse 'HH:MM' 24-hour time string into (hour, minute)."""
    parts = raw.strip().split(":")
    if len(parts) != 2:
        raise ValueError("Time must use HH:MM format (24-hour).")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("Hour must be 0–23 and minute must be 0–59.")
    return hour, minute
