"""In-memory inverted-index rule matcher, mute/dedup/recap, and extra alert matching."""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable

from .models import (
    AlertRule,
    Arbitration,
    BaroState,
    CycleState,
    ExtraAlertEvent,
    Fissure,
    RareInvasion,
    SuppressedMatch,
    UserSettings,
)

_WILDCARD = "*"


@dataclass(frozen=True, slots=True)
class MatchedFissure:
    """A fissure matched for a user along with all matching rule names."""

    fissure: Fissure
    rule_names: tuple[str, ...]
    rule_ids: tuple[str, ...]


class RuleMatcher:
    """O(matches) inverted index keyed by (mode, tier_lower, mission_lower).

    Wildcard `"*"` is used for rules that leave modes, tiers, or missions empty.
    Every user rule change updates the cache write-through with zero Config reads
    during poll cycles.
    """

    def __init__(self) -> None:
        self._users: dict[int, UserSettings] = {}
        self._index: dict[tuple[str, str, str], set[tuple[int, str]]] = defaultdict(set)
        self._rule_map: dict[tuple[int, str], AlertRule] = {}
        self._user_keys: dict[int, set[tuple[str, str, str]]] = defaultdict(set)
        self._cooldowns: dict[tuple[int, str], float] = {}
        self._active_rule_count: int = 0

    @property
    def user_count(self) -> int:
        return len(self._users)

    @property
    def active_rule_count(self) -> int:
        return self._active_rule_count

    @property
    def paused_dm_count(self) -> int:
        return sum(1 for u in self._users.values() if u.dm_paused)

    def has_active_fissure_alerts(self, now_ts: float | None = None) -> bool:
        now = time.time() if now_ts is None else now_ts
        for settings in self._users.values():
            if settings.paused or settings.dm_paused or settings.snooze_until > now:
                continue
            if settings.has_enabled_rules():
                return True
        return False

    def has_active_extras(self, now_ts: float | None = None) -> bool:
        return bool(self.needed_extra_sources(now_ts=now_ts))

    def needed_extra_sources(self, now_ts: float | None = None) -> set[str]:
        """Return the set of non-fissure endpoints needed by currently active users."""
        now = time.time() if now_ts is None else now_ts
        sources: set[str] = set()
        for settings in self._users.values():
            if settings.paused or settings.dm_paused or settings.snooze_until > now:
                continue
            sources.update(settings.extras.needed_sources())
        return sources

    def has_active_alerts(self, now_ts: float | None = None) -> bool:
        """Return True if at least one active user has any fissure or extra alert enabled."""
        now = time.time() if now_ts is None else now_ts
        for settings in self._users.values():
            if settings.is_alerting_active(now):
                return True
        return False

    def next_snooze_expiry(self, now_ts: float | None = None) -> float | None:
        """Return the earliest upcoming snooze expiry among otherwise active users."""
        now = time.time() if now_ts is None else now_ts
        earliest: float | None = None
        for settings in self._users.values():
            if settings.paused or settings.dm_paused or not settings.has_any_subscription():
                continue
            if settings.snooze_until > now:
                if earliest is None or settings.snooze_until < earliest:
                    earliest = float(settings.snooze_until)
        return earliest

    def get_user(self, user_id: int) -> UserSettings | None:
        return self._users.get(user_id)

    def iter_users(self) -> Iterable[UserSettings]:
        return list(self._users.values())

    def load_all(self, all_settings: Iterable[UserSettings]) -> None:
        self.clear()
        for settings in all_settings:
            self.set_user(settings)

    def clear(self) -> None:
        self._users.clear()
        self._index.clear()
        self._rule_map.clear()
        self._user_keys.clear()
        self._cooldowns.clear()
        self._active_rule_count = 0

    def remove_user(self, user_id: int) -> None:
        self._unindex_user(user_id)
        self._users.pop(user_id, None)
        for k in [k for k in self._cooldowns if k[0] == user_id]:
            self._cooldowns.pop(k, None)

    def _unindex_user(self, user_id: int) -> None:
        old_settings = self._users.get(user_id)
        if old_settings is not None:
            self._active_rule_count -= sum(1 for r in old_settings.rules if r.enabled)
            for rule in old_settings.rules:
                self._rule_map.pop((user_id, rule.id), None)

        keys = self._user_keys.pop(user_id, None)
        if keys:
            for key in keys:
                bucket = self._index.get(key)
                if bucket is None:
                    continue
                bucket = {entry for entry in bucket if entry[0] != user_id}
                if bucket:
                    self._index[key] = bucket
                else:
                    self._index.pop(key, None)

    def set_user(self, settings: UserSettings) -> None:
        """Insert or update a user's settings and refresh their index entries."""
        self._unindex_user(settings.user_id)
        self._users[settings.user_id] = settings
        valid_ids = {r.id for r in settings.rules}
        for key in [k for k in self._cooldowns if k[0] == settings.user_id and k[1] not in valid_ids]:
            self._cooldowns.pop(key, None)

        user_keys: set[tuple[str, str, str]] = set()
        enabled_count = 0
        for rule in settings.rules:
            self._rule_map[(settings.user_id, rule.id)] = rule
            if not rule.enabled:
                continue
            enabled_count += 1
            modes = rule.modes if rule.modes else (_WILDCARD,)
            tiers = tuple(t.lower() for t in rule.tiers) if rule.tiers else (_WILDCARD,)
            missions = tuple(m.lower() for m in rule.missions) if rule.missions else (_WILDCARD,)
            for mode in modes:
                for tier in tiers:
                    for mission in missions:
                        key = (mode, tier, mission)
                        self._index[key].add((settings.user_id, rule.id))
                        user_keys.add(key)

        if user_keys:
            self._user_keys[settings.user_id] = user_keys
        self._active_rule_count += enabled_count

    def _candidate_entries(self, fissure: Fissure) -> set[tuple[int, str]]:
        mode = fissure.mode
        tier = fissure.tier.lower()
        mission = fissure.mission_type.lower()
        candidates: set[tuple[int, str]] = set()
        for m_key in (mode, _WILDCARD):
            for t_key in (tier, _WILDCARD):
                for ms_key in (mission, _WILDCARD):
                    bucket = self._index.get((m_key, t_key, ms_key))
                    if bucket:
                        candidates.update(bucket)
        return candidates

    def match_fissure(
        self,
        fissure: Fissure,
        *,
        now_ts: float | None = None,
        respect_user_state: bool = True,
        respect_cooldown: bool = True,
        ignore_time: bool = False,
    ) -> dict[int, list[AlertRule]]:
        """Match a single fissure against indexed rules."""
        now = time.time() if now_ts is None else now_ts
        matches: dict[int, list[AlertRule]] = defaultdict(list)

        for user_id, rule_id in self._candidate_entries(fissure):
            settings = self._users.get(user_id)
            rule = self._rule_map.get((user_id, rule_id))
            if settings is None or rule is None:
                continue

            if respect_user_state:
                if settings.paused or settings.dm_paused or settings.snooze_until > now:
                    continue
                if settings.quiet_hours.is_quiet(now):
                    continue
                if settings.is_rule_muted(rule.id, now):
                    continue

            if not rule.matches_fissure(fissure, now_ts=now, ignore_time=ignore_time):
                continue

            if respect_cooldown and rule.cooldown_minutes > 0:
                last_sent = self._cooldowns.get((user_id, rule.id), 0.0)
                if now - last_sent < rule.cooldown_minutes * 60:
                    continue

            matches[user_id].append(rule)

        return matches

    def match_batch(
        self,
        fissures: Iterable[Fissure],
        *,
        now_ts: float | None = None,
        respect_user_state: bool = True,
        respect_cooldown: bool = True,
        ignore_time: bool = False,
    ) -> dict[int, list[MatchedFissure]]:
        """Match a batch of fissures, deduplicating per user & coalescing rule names."""
        deliverable, _ = self.match_batch_detailed(
            fissures,
            now_ts=now_ts,
            respect_user_state=respect_user_state,
            respect_cooldown=respect_cooldown,
            ignore_time=ignore_time,
        )
        return deliverable

    def match_batch_detailed(
        self,
        fissures: Iterable[Fissure],
        *,
        now_ts: float | None = None,
        respect_user_state: bool = True,
        respect_cooldown: bool = True,
        ignore_time: bool = False,
    ) -> tuple[dict[int, list[MatchedFissure]], dict[int, list[SuppressedMatch]]]:
        """Match fissures returning `(deliverable, suppressed_by_quiet_or_snooze)`."""
        now = time.time() if now_ts is None else now_ts
        per_user: dict[int, dict[str, tuple[Fissure, list[str], list[str]]]] = defaultdict(dict)
        suppressed_raw: dict[int, dict[str, tuple[Fissure, list[str], str]]] = defaultdict(dict)

        for fissure in fissures:
            for user_id, rule_id in self._candidate_entries(fissure):
                settings = self._users.get(user_id)
                rule = self._rule_map.get((user_id, rule_id))
                if settings is None or rule is None:
                    continue
                if not rule.matches_fissure(fissure, now_ts=now, ignore_time=ignore_time):
                    continue

                if respect_user_state:
                    if settings.paused or settings.dm_paused:
                        continue
                    if settings.is_rule_muted(rule.id, now):
                        continue
                    suppress_reason: str | None = None
                    if settings.snooze_until > now:
                        suppress_reason = "snoozed"
                    elif settings.quiet_hours.is_quiet(now):
                        suppress_reason = "quiet_hours"
                    if suppress_reason is not None:
                        entry = suppressed_raw[user_id].get(fissure.id)
                        if entry is None:
                            suppressed_raw[user_id][fissure.id] = (fissure, [rule.name], suppress_reason)
                        elif rule.name not in entry[1]:
                            entry[1].append(rule.name)
                        continue

                if respect_cooldown and rule.cooldown_minutes > 0:
                    last_sent = self._cooldowns.get((user_id, rule.id), 0.0)
                    if now - last_sent < rule.cooldown_minutes * 60:
                        continue

                entry = per_user[user_id].get(fissure.id)
                if entry is None:
                    per_user[user_id][fissure.id] = (fissure, [rule.name], [rule.id])
                else:
                    _, names, ids = entry
                    if rule.id not in ids:
                        ids.append(rule.id)
                        names.append(rule.name)

        result: dict[int, list[MatchedFissure]] = {}
        for user_id, items in per_user.items():
            matched = [
                MatchedFissure(
                    fissure=f,
                    rule_names=tuple(sorted(names)),
                    rule_ids=tuple(ids),
                )
                for f, names, ids in items.values()
            ]
            matched.sort(key=lambda mf: (mf.fissure.expiry_ts, mf.fissure.tier, mf.fissure.node))
            result[user_id] = matched

        suppressed: dict[int, list[SuppressedMatch]] = {}
        now_int = int(now)
        for user_id, items in suppressed_raw.items():
            suppressed[user_id] = [
                SuppressedMatch(
                    fissure=f,
                    rule_names=tuple(sorted(names)),
                    reason=reason,
                    suppressed_at=now_int,
                )
                for f, names, reason in items.values()
            ]
        return result, suppressed

    def match_extra_events(
        self,
        events: Iterable[ExtraAlertEvent],
        *,
        now_ts: float | None = None,
    ) -> dict[int, list[ExtraAlertEvent]]:
        """Match non-fissure alert events (Arbitration, Invasions, Baro, Cycles) to users."""
        now = time.time() if now_ts is None else now_ts
        event_list = list(events)
        if not event_list:
            return {}

        per_user: dict[int, list[ExtraAlertEvent]] = defaultdict(list)
        for settings in self._users.values():
            if settings.paused or settings.dm_paused or settings.snooze_until > now:
                continue
            if settings.quiet_hours.is_quiet(now):
                continue
            extras = settings.extras
            if not extras.any_enabled():
                continue

            for ev in event_list:
                if ev.kind == "arbitration" and isinstance(ev.payload, Arbitration):
                    if extras.arbitration.matches(ev.payload):
                        per_user[settings.user_id].append(ev)
                elif ev.kind == "invasion" and isinstance(ev.payload, RareInvasion):
                    if extras.invasions.enabled and ev.payload.reward_category in extras.invasions.rewards:
                        per_user[settings.user_id].append(ev)
                elif ev.kind == "baro_arrive" and isinstance(ev.payload, BaroState):
                    if extras.baro.enabled:
                        per_user[settings.user_id].append(ev)
                elif ev.kind == "baro_depart" and isinstance(ev.payload, BaroState):
                    if extras.baro.enabled and extras.baro.before_departure_hours > 0:
                        if ev.payload.expiry_ts - now <= extras.baro.before_departure_hours * 3600:
                            per_user[settings.user_id].append(ev)
                elif ev.kind == "cycle_lead" and isinstance(ev.payload, CycleState):
                    cy = extras.cycles
                    c = ev.payload
                    if (
                        cy.enabled
                        and c.world == "cetus"
                        and cy.cetus_night
                        and cy.cetus_night_lead_minutes > 0
                        and 0 < c.expiry_ts - now <= cy.cetus_night_lead_minutes * 60
                    ):
                        per_user[settings.user_id].append(ev)
                elif ev.kind == "cycle" and isinstance(ev.payload, CycleState):
                    cy = extras.cycles
                    if not cy.enabled:
                        continue
                    c = ev.payload
                    if c.world == "cetus":
                        if c.state == "day" and cy.cetus_day:
                            per_user[settings.user_id].append(ev)
                        elif c.state == "night" and cy.cetus_night and cy.cetus_night_lead_minutes == 0:
                            per_user[settings.user_id].append(ev)
                    elif c.world == "cambion" and c.state in cy.cambion_states:
                        per_user[settings.user_id].append(ev)
                    elif c.world == "vallis" and c.state in cy.vallis_states:
                        per_user[settings.user_id].append(ev)
                    elif c.world == "duviri" and c.state in cy.duviri_states:
                        per_user[settings.user_id].append(ev)

        return dict(per_user)

    def record_notified(
        self,
        user_id: int,
        matched_items: Iterable[MatchedFissure],
        *,
        now_ts: float | None = None,
    ) -> None:
        """Record cooldown timestamps after a DM is successfully sent."""
        now = time.time() if now_ts is None else now_ts
        for item in matched_items:
            for rule_id in item.rule_ids:
                rule = self._rule_map.get((user_id, rule_id))
                if rule is not None and rule.cooldown_minutes > 0:
                    self._cooldowns[(user_id, rule_id)] = now

    def prune_cooldowns(self, *, now_ts: float | None = None) -> int:
        now = time.time() if now_ts is None else now_ts
        removed = 0
        for key in list(self._cooldowns):
            rule = self._rule_map.get(key)
            if rule is None or rule.cooldown_minutes <= 0:
                self._cooldowns.pop(key, None)
                removed += 1
                continue
            if now - self._cooldowns[key] >= rule.cooldown_minutes * 60:
                self._cooldowns.pop(key, None)
                removed += 1
        return removed

    def match_for_user(
        self,
        user_id: int,
        fissures: Iterable[Fissure],
        *,
        now_ts: float | None = None,
        ignore_time: bool = True,
    ) -> list[MatchedFissure]:
        """Return active fissures matching a specific user's enabled rules (for preview/now)."""
        settings = self._users.get(user_id)
        if settings is None or not settings.has_enabled_rules():
            return []
        now = time.time() if now_ts is None else now_ts
        results: list[MatchedFissure] = []
        for fissure in fissures:
            if fissure.is_expired(now):
                continue
            names: list[str] = []
            ids: list[str] = []
            for rule in settings.rules:
                if rule.matches_fissure(fissure, now_ts=now, ignore_time=ignore_time):
                    names.append(rule.name)
                    ids.append(rule.id)
            if ids:
                results.append(
                    MatchedFissure(
                        fissure=fissure,
                        rule_names=tuple(names),
                        rule_ids=tuple(ids),
                    )
                )
        results.sort(key=lambda mf: (mf.fissure.expiry_ts, mf.fissure.tier, mf.fissure.node))
        return results
