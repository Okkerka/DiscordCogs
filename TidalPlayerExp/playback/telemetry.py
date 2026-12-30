"""Zero-dependency, bounded, secret-safe runtime telemetry for TidalPlayerExp."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import gc
import json
import logging
import math
import platform
import re
import sys
import threading
import time
from typing import Any

try:
    import resource
except ImportError:  # pragma: no cover - Windows does not ship resource
    resource = None  # type: ignore[assignment]

log = logging.getLogger("red.tidalplayerexp.telemetry")

_MAX_STAGES = 128
_MAX_SAMPLES = 256
_MAX_COUNTERS = 128
_MAX_INCIDENTS = 100
_MAX_EVENTS = 100
_MAX_TIMELINE_MINUTES = 60
_MAX_LOOP_LAG_SAMPLES = 256
_MAX_LOOP_LAG_SPIKES = 10
_REPORT_CHAR_LIMIT = 1950
_SCHEMA_VERSION = 1

_HISTOGRAM_BOUNDS_MS = (50.0, 100.0, 250.0, 500.0, 1000.0, 2000.0, 5000.0, 10000.0, 30000.0)
_HISTOGRAM_LABELS = (
    "<=50ms",
    "<=100ms",
    "<=250ms",
    "<=500ms",
    "<=1s",
    "<=2s",
    "<=5s",
    "<=10s",
    "<=30s",
    ">30s",
)

_SAFE_LABEL_RE = re.compile(r"[^a-z0-9_.-]+")
_SAFE_DETAIL_ALLOW_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

_SLOW_THRESHOLDS: dict[str, float] = {
    "resolve": 8.0,
    "ffmpeg_prime": 5.0,
    "ffmpeg_create": 10.0,
    "ffmpeg_probe": 5.0,
    "track_prepare": 10.0,
    "youtube_metadata": 5.0,
    "youtube_match": 4.0,
    "youtube_start_delay": 5.0,
    "tidal_api": 5.0,
    "spotify_api": 6.0,
    "provider_search": 8.0,
    "extractor_child": 10.0,
    "recommendations": 8.0,
    "lastfm_api": 5.0,
    "import_collection": 30.0,
    "controller_refresh": 4.0,
    "voice_connect": 8.0,
    "playback_op": 5.0,
    "command": 10.0,
}
_DEFAULT_SLOW_THRESHOLD = 6.0

_HIT_RATE_SPECS: tuple[tuple[str, tuple[str, str], tuple[str, str]], ...] = (
    ("prefetch", ("prefetch", "hit"), ("prefetch", "miss")),
    ("search", ("cache", "search_hit"), ("cache", "search_miss")),
    ("rec_search", ("cache", "rec_search_hit"), ("cache", "rec_search_miss")),
    ("track", ("cache", "track_hit"), ("cache", "track_miss")),
    ("isrc", ("cache", "isrc_hit"), ("cache", "isrc_miss")),
    ("lastfm", ("cache", "lastfm_hit"), ("cache", "lastfm_miss")),
    ("coalesce", ("cache", "coalesce_hit"), ("cache", "coalesce_miss")),
)

_VALID_OUTCOMES = ("ok", "error", "timeout", "cancelled", "warning")


def _safe_label(value: object, limit: int = 32) -> str:
    """Normalize metric labels to bounded safe identifiers (never user/URL data)."""
    if not isinstance(value, str):
        return "unknown"
    cleaned = _SAFE_LABEL_RE.sub("_", value.strip().lower()).strip("_.-")
    return cleaned[:limit] or "unknown"


def _safe_detail(value: object, limit: int = 48) -> str:
    """Allow only short identifier-like details; reject URLs, spaces, or secret text."""
    if not isinstance(value, str):
        return ""
    stripped = value.strip()
    if not stripped or not _SAFE_DETAIL_ALLOW_RE.fullmatch(stripped):
        return ""
    return stripped[:limit].strip("_.-")


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * pct
    low = int(rank)
    high = min(len(sorted_values) - 1, low + 1)
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


def _histogram_bucket_index(elapsed_seconds: float) -> int:
    ms = max(0.0, elapsed_seconds * 1000.0)
    for idx, upper in enumerate(_HISTOGRAM_BOUNDS_MS):
        if ms <= upper:
            return idx
    return len(_HISTOGRAM_BOUNDS_MS)


def _format_duration_ms(seconds: float) -> str:
    ms = max(0.0, seconds * 1000.0)
    if ms >= 10_000.0:
        return f"{seconds:.1f}s"
    if ms >= 1_000.0:
        return f"{seconds:.2f}s"
    return f"{ms:.0f}ms"


def _format_age(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    minutes, rem = divmod(secs, 60)
    if minutes < 60:
        return f"{minutes}m{rem:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _utc_iso(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_minute_iso(minute_epoch: int) -> str:
    return datetime.fromtimestamp(minute_epoch * 60, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def collect_process_metrics() -> dict[str, Any]:
    """Collect safe stdlib-only process resource stats without paths/hostnames/env."""
    metrics: dict[str, Any] = {
        "python_version": platform.python_version(),
        "os": sys.platform,
        "gc_counts": list(gc.get_count()),
    }
    try:
        metrics["asyncio_tasks"] = len(asyncio.all_tasks())
    except RuntimeError:
        metrics["asyncio_tasks"] = 0

    proc_found = False
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith(("VmRSS:", "VmHWM:", "VmSize:")):
                        parts = line.split()
                        if len(parts) >= 2:
                            key = line.split(":", 1)[0]
                            mb = round(int(parts[1]) / 1024.0, 2)
                            if key == "VmRSS":
                                metrics["rss_mb"] = mb
                            elif key == "VmHWM":
                                metrics["peak_rss_mb"] = mb
                            elif key == "VmSize":
                                metrics["vms_mb"] = mb
                            proc_found = True
                    elif line.startswith("Threads:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            metrics["threads"] = int(parts[1])
                            proc_found = True
                    elif line.startswith("FDSize:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            metrics["fd_table_size"] = int(parts[1])
                            proc_found = True
        except (OSError, ValueError):
            pass

    if not proc_found and resource is not None:
        try:
            ru_maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
            metrics["peak_rss_mb"] = round(float(ru_maxrss) / divisor, 2)
        except (OSError, ValueError, AttributeError):
            pass

    return metrics


@dataclass(slots=True)
class _StageStats:
    samples: deque[float] = field(default_factory=lambda: deque(maxlen=_MAX_SAMPLES))
    buckets: list[int] = field(default_factory=lambda: [0] * len(_HISTOGRAM_LABELS))
    ok: int = 0
    error: int = 0
    timeout: int = 0
    cancelled: int = 0
    slow: int = 0
    total_seconds: float = 0.0
    min_seconds: float | None = None
    max_seconds: float = 0.0
    threshold: float = _DEFAULT_SLOW_THRESHOLD
    last_error_type: str = ""
    last_slow_seconds: float = 0.0
    last_seen_at: float = 0.0

    @property
    def count(self) -> int:
        return self.ok + self.error + self.timeout + self.cancelled


@dataclass(frozen=True, slots=True)
class _ActiveOp:
    op_id: int
    stage: str
    tag: str
    started_at: float
    threshold: float


@dataclass(frozen=True, slots=True)
class _Incident:
    occurred_at: float
    wall_at: float
    stage: str
    tag: str
    outcome: str
    elapsed_seconds: float
    detail: str


@dataclass(frozen=True, slots=True)
class _Event:
    occurred_at: float
    wall_at: float
    category: str
    action: str
    outcome: str
    elapsed_seconds: float | None
    detail: str


@dataclass(frozen=True, slots=True)
class _LoopLagSpike:
    occurred_at: float
    wall_at: float
    lag_seconds: float
    active_ops: tuple[str, ...]
    asyncio_tasks: int


@dataclass(slots=True)
class _MinuteBucket:
    minute_epoch: int
    ops: int = 0
    errors: int = 0
    timeouts: int = 0
    slow: int = 0
    tracks_started: int = 0
    tracks_failed: int = 0
    commands: int = 0


class PlaybackTelemetry:
    """In-memory bounded latency, histogram, timeline, event, and stuck-op tracker."""

    __slots__ = (
        "_lock",
        "_clock",
        "_wall_clock",
        "_started_at",
        "_next_op_id",
        "_stages",
        "_in_flight",
        "_incidents",
        "_events",
        "_timeline",
        "_counters",
        "_loop_lag_samples",
        "_loop_lag_spikes",
        "_loop_lag_count",
        "_loop_lag_max",
        "_loop_lag_over_100ms",
        "_loop_lag_over_500ms",
    )

    def __init__(self, *, clock: Any = time.monotonic, wall_clock: Any = time.time) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._wall_clock = wall_clock
        self._started_at: float = float(clock())
        self._next_op_id: int = 1
        self._stages: dict[tuple[str, str], _StageStats] = {}
        self._in_flight: dict[int, _ActiveOp] = {}
        self._incidents: deque[_Incident] = deque(maxlen=_MAX_INCIDENTS)
        self._events: deque[_Event] = deque(maxlen=_MAX_EVENTS)
        self._timeline: deque[_MinuteBucket] = deque(maxlen=_MAX_TIMELINE_MINUTES)
        self._counters: dict[tuple[str, str], int] = {}
        self._loop_lag_samples: deque[float] = deque(maxlen=_MAX_LOOP_LAG_SAMPLES)
        self._loop_lag_spikes: deque[_LoopLagSpike] = deque(maxlen=_MAX_LOOP_LAG_SPIKES)
        self._loop_lag_count: int = 0
        self._loop_lag_max: float = 0.0
        self._loop_lag_over_100ms: int = 0
        self._loop_lag_over_500ms: int = 0

    def _threshold_for(self, safe_stage: str, slow_threshold: float | None) -> float:
        if slow_threshold is not None and slow_threshold > 0:
            return float(slow_threshold)
        return _SLOW_THRESHOLDS.get(safe_stage, _DEFAULT_SLOW_THRESHOLD)

    def _timeline_bucket_locked(self, wall_now: float) -> _MinuteBucket:
        minute_epoch = int(wall_now // 60)
        if self._timeline and self._timeline[-1].minute_epoch == minute_epoch:
            return self._timeline[-1]
        bucket = _MinuteBucket(minute_epoch=minute_epoch)
        self._timeline.append(bucket)
        return bucket

    @contextmanager
    def track(
        self,
        stage: str,
        tag: str = "default",
        *,
        slow_threshold: float | None = None,
    ) -> Iterator[None]:
        """Measure one operation, track live in-flight state, and log slow/stuck ops."""
        safe_stage = _safe_label(stage)
        safe_tag = _safe_label(tag)
        threshold = self._threshold_for(safe_stage, slow_threshold)
        started_at = float(self._clock())
        with self._lock:
            op_id = self._next_op_id
            self._next_op_id += 1
            self._in_flight[op_id] = _ActiveOp(op_id, safe_stage, safe_tag, started_at, threshold)

        outcome = "ok"
        detail = ""
        try:
            yield
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except (TimeoutError, asyncio.TimeoutError):
            outcome = "timeout"
            detail = "TimeoutError"
            raise
        except Exception as exc:
            outcome = "error"
            detail = _safe_detail(type(exc).__name__) or "Error"
            raise
        finally:
            finished_at = float(self._clock())
            wall_now = float(self._wall_clock())
            elapsed = max(0.0, finished_at - started_at)
            is_slow = elapsed >= threshold and outcome != "cancelled"
            self._record(safe_stage, safe_tag, outcome, elapsed, is_slow, finished_at, wall_now, detail, threshold)
            with self._lock:
                self._in_flight.pop(op_id, None)
            if outcome == "timeout" or is_slow:
                log.warning(
                    "Telemetry slow/stuck stage=%s tag=%s outcome=%s elapsed_ms=%d detail=%s",
                    safe_stage,
                    safe_tag,
                    outcome,
                    int(round(elapsed * 1000.0)),
                    detail or "none",
                )

    def observe(
        self,
        stage: str,
        tag: str = "default",
        elapsed_seconds: float = 0.0,
        *,
        outcome: str = "ok",
        detail: str = "",
        slow_threshold: float | None = None,
    ) -> None:
        """Record a pre-measured duration without registering an active in-flight op."""
        safe_stage = _safe_label(stage)
        safe_tag = _safe_label(tag)
        safe_outcome = outcome if outcome in ("ok", "error", "timeout", "cancelled") else "ok"
        safe_detail = _safe_detail(detail)
        elapsed = max(0.0, float(elapsed_seconds)) if math.isfinite(elapsed_seconds) else 0.0
        threshold = self._threshold_for(safe_stage, slow_threshold)
        finished_at = float(self._clock())
        wall_now = float(self._wall_clock())
        is_slow = elapsed >= threshold and safe_outcome != "cancelled"
        self._record(safe_stage, safe_tag, safe_outcome, elapsed, is_slow, finished_at, wall_now, safe_detail, threshold)
        if safe_outcome == "timeout" or is_slow:
            log.warning(
                "Telemetry slow/stuck stage=%s tag=%s outcome=%s elapsed_ms=%d detail=%s",
                safe_stage,
                safe_tag,
                safe_outcome,
                int(round(elapsed * 1000.0)),
                safe_detail or "none",
            )

    def _record(
        self,
        stage: str,
        tag: str,
        outcome: str,
        elapsed: float,
        is_slow: bool,
        finished_at: float,
        wall_now: float,
        detail: str,
        threshold: float,
    ) -> None:
        key = (stage, tag)
        with self._lock:
            bucket = self._timeline_bucket_locked(wall_now)
            bucket.ops += 1
            if stage == "command":
                bucket.commands += 1
            if outcome == "error":
                bucket.errors += 1
            elif outcome == "timeout":
                bucket.timeouts += 1
            if is_slow:
                bucket.slow += 1

            stats = self._stages.get(key)
            if stats is None:
                if len(self._stages) >= _MAX_STAGES:
                    return
                stats = _StageStats(threshold=threshold)
                self._stages[key] = stats
            stats.threshold = threshold
            stats.last_seen_at = finished_at
            if outcome == "ok":
                stats.ok += 1
            elif outcome == "timeout":
                stats.timeout += 1
                stats.last_error_type = detail or "TimeoutError"
            elif outcome == "error":
                stats.error += 1
                stats.last_error_type = detail or "Error"
            elif outcome == "cancelled":
                stats.cancelled += 1
            if is_slow:
                stats.slow += 1
                stats.last_slow_seconds = elapsed
            if outcome != "cancelled":
                stats.samples.append(elapsed)
                stats.total_seconds += elapsed
                if stats.min_seconds is None or elapsed < stats.min_seconds:
                    stats.min_seconds = elapsed
                if elapsed > stats.max_seconds:
                    stats.max_seconds = elapsed
                stats.buckets[_histogram_bucket_index(elapsed)] += 1
            if outcome in ("timeout", "error") or is_slow:
                self._incidents.append(
                    _Incident(finished_at, wall_now, stage, tag, outcome, elapsed, detail)
                )

    def incr(self, category: str, label: str, amount: int = 1) -> None:
        """Increment a bounded low-cardinality counter."""
        if amount == 0:
            return
        safe_cat = _safe_label(category)
        safe_lbl = _safe_label(label)
        key = (safe_cat, safe_lbl)
        with self._lock:
            if key not in self._counters and len(self._counters) >= _MAX_COUNTERS:
                return
            self._counters[key] = self._counters.get(key, 0) + amount
            if amount > 0 and safe_cat == "playback":
                if safe_lbl == "started":
                    self._timeline_bucket_locked(float(self._wall_clock())).tracks_started += amount
                elif safe_lbl == "failed":
                    self._timeline_bucket_locked(float(self._wall_clock())).tracks_failed += amount

    def record_event(
        self,
        category: str,
        action: str,
        *,
        outcome: str = "ok",
        elapsed_seconds: float | None = None,
        detail: str = "",
    ) -> None:
        """Append a bounded sanitized lifecycle/error event to the ring buffer."""
        safe_cat = _safe_label(category)
        safe_action = _safe_label(action)
        safe_outcome = outcome if outcome in _VALID_OUTCOMES else "ok"
        safe_detail = _safe_detail(detail)
        elapsed = (
            max(0.0, float(elapsed_seconds))
            if elapsed_seconds is not None and math.isfinite(elapsed_seconds)
            else None
        )
        now_mono = float(self._clock())
        now_wall = float(self._wall_clock())
        with self._lock:
            self._events.append(
                _Event(now_mono, now_wall, safe_cat, safe_action, safe_outcome, elapsed, safe_detail)
            )

    def record_loop_lag(self, lag_seconds: float) -> None:
        """Record an event-loop scheduling lag sample and capture spike forensics."""
        lag = max(0.0, float(lag_seconds)) if math.isfinite(lag_seconds) else 0.0
        now_mono = float(self._clock())
        now_wall = float(self._wall_clock())
        task_count = 0
        if lag >= 0.5:
            try:
                task_count = len(asyncio.all_tasks())
            except RuntimeError:
                task_count = 0
        with self._lock:
            self._loop_lag_samples.append(lag)
            self._loop_lag_count += 1
            if lag > self._loop_lag_max:
                self._loop_lag_max = lag
            if lag >= 0.1:
                self._loop_lag_over_100ms += 1
            if lag >= 0.5:
                self._loop_lag_over_500ms += 1
                active_ops = tuple(f"{op.stage}/{op.tag}" for op in self._in_flight.values())
                self._loop_lag_spikes.append(
                    _LoopLagSpike(now_mono, now_wall, lag, active_ops, task_count)
                )
                self._events.append(
                    _Event(
                        now_mono,
                        now_wall,
                        "event_loop",
                        "lag_spike",
                        "warning",
                        lag,
                        f"active_{len(active_ops)}",
                    )
                )
        if lag >= 0.5:
            log.warning("Telemetry event-loop lag spike lag_ms=%d", int(round(lag * 1000.0)))

    def loop_lag_summary(self) -> dict[str, Any]:
        """Return bounded event-loop lag statistics and recent spike snapshots."""
        with self._lock:
            ordered = sorted(self._loop_lag_samples)
            count = self._loop_lag_count
            max_s = self._loop_lag_max
            over_100 = self._loop_lag_over_100ms
            over_500 = self._loop_lag_over_500ms
            spikes = list(reversed(self._loop_lag_spikes))
        return {
            "samples": count,
            "p50_ms": round(_percentile(ordered, 0.50) * 1000.0, 1),
            "p95_ms": round(_percentile(ordered, 0.95) * 1000.0, 1),
            "max_ms": round(max_s * 1000.0, 1),
            "spikes_over_100ms": over_100,
            "spikes_over_500ms": over_500,
            "recent_spikes": [
                {
                    "occurred_at_utc": _utc_iso(sp.wall_at),
                    "lag_ms": round(sp.lag_seconds * 1000.0, 1),
                    "active_tidal_ops": list(sp.active_ops),
                    "asyncio_tasks": sp.asyncio_tasks,
                }
                for sp in spikes
            ],
        }

    def counters(self) -> dict[tuple[str, str], int]:
        """Return a snapshot copy of all counters."""
        with self._lock:
            return dict(self._counters)

    def hit_rates(self) -> dict[str, dict[str, Any]]:
        """Return cache/prefetch/coalesce hit-rate breakdowns."""
        with self._lock:
            ctrs = dict(self._counters)
        rates: dict[str, dict[str, Any]] = {}
        for name, hit_key, miss_key in _HIT_RATE_SPECS:
            hits = ctrs.get(hit_key, 0)
            misses = ctrs.get(miss_key, 0)
            total = hits + misses
            if total > 0:
                rates[name] = {
                    "hits": hits,
                    "misses": misses,
                    "total": total,
                    "hit_rate_pct": round((hits * 100.0) / total, 1),
                }
        return rates

    def active_operations(self, now: float | None = None) -> list[dict[str, Any]]:
        """Return currently running operations ordered longest-running first."""
        clock_now = float(self._clock()) if now is None else float(now)
        with self._lock:
            ops = list(self._in_flight.values())
        items = [
            {
                "stage": op.stage,
                "tag": op.tag,
                "elapsed_seconds": max(0.0, clock_now - op.started_at),
                "threshold_seconds": op.threshold,
                "stuck": (clock_now - op.started_at) >= op.threshold,
            }
            for op in ops
        ]
        items.sort(key=lambda item: item["elapsed_seconds"], reverse=True)
        return items

    def stage_summary(self, now: float | None = None) -> list[dict[str, Any]]:
        """Return per-stage percentile latency, histogram, and outcome counts."""
        clock_now = float(self._clock()) if now is None else float(now)
        with self._lock:
            snapshot = [
                (
                    stage,
                    tag,
                    list(stats.samples),
                    list(stats.buckets),
                    stats.ok,
                    stats.error,
                    stats.timeout,
                    stats.cancelled,
                    stats.slow,
                    stats.total_seconds,
                    stats.min_seconds,
                    stats.max_seconds,
                    stats.threshold,
                    stats.last_error_type,
                    stats.last_seen_at,
                )
                for (stage, tag), stats in self._stages.items()
            ]
        summary: list[dict[str, Any]] = []
        for (
            stage,
            tag,
            samples,
            buckets,
            ok,
            errors,
            timeouts,
            cancelled,
            slow,
            total_s,
            min_s,
            max_s,
            threshold,
            last_error_type,
            last_seen_at,
        ) in snapshot:
            ordered = sorted(samples)
            non_cancelled = ok + errors + timeouts
            avg_s = (total_s / non_cancelled) if non_cancelled > 0 else 0.0
            summary.append(
                {
                    "stage": stage,
                    "tag": tag,
                    "count": ok + errors + timeouts + cancelled,
                    "ok": ok,
                    "errors": errors,
                    "timeouts": timeouts,
                    "cancelled": cancelled,
                    "slow": slow,
                    "min_ms": round((min_s if min_s is not None else 0.0) * 1000.0, 1),
                    "avg_ms": round(avg_s * 1000.0, 1),
                    "p50_ms": round(_percentile(ordered, 0.50) * 1000.0, 1),
                    "p90_ms": round(_percentile(ordered, 0.90) * 1000.0, 1),
                    "p95_ms": round(_percentile(ordered, 0.95) * 1000.0, 1),
                    "p99_ms": round(_percentile(ordered, 0.99) * 1000.0, 1),
                    "max_ms": round(max_s * 1000.0, 1),
                    "total_seconds": round(total_s, 3),
                    "threshold_seconds": threshold,
                    "last_error_type": last_error_type,
                    "last_seen_age_seconds": round(max(0.0, clock_now - last_seen_at), 1),
                    "histogram": {
                        label: count for label, count in zip(_HISTOGRAM_LABELS, buckets) if count > 0
                    },
                }
            )
        summary.sort(
            key=lambda item: (item["timeouts"] + item["errors"] + item["slow"], item["p95_ms"], item["count"]),
            reverse=True,
        )
        return summary

    def timeline_summary(self) -> list[dict[str, Any]]:
        """Return rolling per-minute counts ordered oldest to newest."""
        with self._lock:
            buckets = list(self._timeline)
        return [
            {
                "minute_utc": _utc_minute_iso(b.minute_epoch),
                "ops": b.ops,
                "errors": b.errors,
                "timeouts": b.timeouts,
                "slow": b.slow,
                "tracks_started": b.tracks_started,
                "tracks_failed": b.tracks_failed,
                "commands": b.commands,
            }
            for b in buckets
        ]

    def recent_incidents(self, now: float | None = None) -> list[dict[str, Any]]:
        """Return recent slow/timeout/error incidents, newest first."""
        clock_now = float(self._clock()) if now is None else float(now)
        with self._lock:
            incidents = list(reversed(self._incidents))
        return [
            {
                "occurred_at_utc": _utc_iso(inc.wall_at),
                "age_seconds": max(0.0, clock_now - inc.occurred_at),
                "stage": inc.stage,
                "tag": inc.tag,
                "outcome": inc.outcome,
                "elapsed_seconds": inc.elapsed_seconds,
                "detail": inc.detail,
            }
            for inc in incidents
        ]

    def recent_events(self, now: float | None = None) -> list[dict[str, Any]]:
        """Return recent sanitized lifecycle/error events, newest first."""
        clock_now = float(self._clock()) if now is None else float(now)
        with self._lock:
            events = list(reversed(self._events))
        return [
            {
                "occurred_at_utc": _utc_iso(ev.wall_at),
                "age_seconds": round(max(0.0, clock_now - ev.occurred_at), 1),
                "category": ev.category,
                "action": ev.action,
                "outcome": ev.outcome,
                "elapsed_ms": round(ev.elapsed_seconds * 1000.0, 1) if ev.elapsed_seconds is not None else None,
                "detail": ev.detail,
            }
            for ev in events
        ]

    def compute_health_flags(
        self,
        *,
        runtime_use: dict[str, Any] | None = None,
        diagnostics: list[str] | None = None,
        sessions: list[dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Detect actionable bottlenecks, stuck operations, errors, and dependency issues."""
        clock_now = float(self._clock()) if now is None else float(now)
        flags: list[dict[str, Any]] = []

        for op in self.active_operations(now=clock_now):
            if op["stuck"]:
                flags.append(
                    {
                        "severity": "critical",
                        "code": "stuck_operation",
                        "target": f"{op['stage']}/{op['tag']}",
                        "message": (
                            f"Active op running {_format_duration_ms(op['elapsed_seconds'])} "
                            f"(threshold {op['threshold_seconds']:.1f}s)"
                        ),
                    }
                )

        if diagnostics:
            for line in diagnostics:
                lower = str(line).lower()
                if "incompatible" in lower or "unavailable" in lower:
                    flags.append(
                        {
                            "severity": "critical",
                            "code": "dependency_issue",
                            "target": "diagnostics",
                            "message": str(line)[:160],
                        }
                    )

        for st in self.stage_summary(now=clock_now):
            target = f"{st['stage']}/{st['tag']}"
            if st["timeouts"] > 0:
                flags.append(
                    {
                        "severity": "warning",
                        "code": "stage_timeouts",
                        "target": target,
                        "message": f"{st['timeouts']} timeout(s) out of {st['count']} call(s)",
                    }
                )
            fail_count = st["errors"] + st["timeouts"]
            if st["count"] >= 3 and (fail_count / st["count"]) >= 0.15:
                pct = round((fail_count * 100.0) / st["count"], 1)
                flags.append(
                    {
                        "severity": "warning",
                        "code": "high_error_rate",
                        "target": target,
                        "message": f"{pct}% failure rate ({fail_count}/{st['count']})",
                    }
                )
            if st["p95_ms"] >= st["threshold_seconds"] * 1000.0:
                flags.append(
                    {
                        "severity": "warning",
                        "code": "high_latency_p95",
                        "target": target,
                        "message": (
                            f"p95 {_format_duration_ms(st['p95_ms'] / 1000.0)} "
                            f">= {st['threshold_seconds']:.1f}s threshold"
                        ),
                    }
                )

        lag = self.loop_lag_summary()
        if lag["samples"] > 0 and (lag["p95_ms"] >= 100.0 or lag["max_ms"] >= 500.0):
            message = (
                f"p95={lag['p95_ms']}ms max={lag['max_ms']}ms "
                f"spikes>500ms={lag['spikes_over_500ms']}"
            )
            if lag["recent_spikes"]:
                latest = lag["recent_spikes"][0]
                message += (
                    f" last={latest['occurred_at_utc']} "
                    f"active_tidal_ops={len(latest['active_tidal_ops'])}"
                )
            flags.append(
                {
                    "severity": "warning",
                    "code": "event_loop_lag",
                    "target": "event_loop",
                    "message": message,
                }
            )

        if runtime_use:
            last_ffmpeg_failure = runtime_use.get("ffmpeg_last_failure")
            if last_ffmpeg_failure:
                flags.append(
                    {
                        "severity": "warning",
                        "code": "ffmpeg_last_failure",
                        "target": "ffmpeg",
                        "message": str(last_ffmpeg_failure)[:120],
                    }
                )
            retired = runtime_use.get("retired_sessions", 0)
            if isinstance(retired, int) and retired > 0:
                flags.append(
                    {
                        "severity": "warning",
                        "code": "retired_sessions",
                        "target": "voice_backend",
                        "message": f"{retired} retired session(s) awaiting cleanup",
                    }
                )

        if sessions:
            for sess in sessions:
                lat = sess.get("voice_latency_ms")
                if isinstance(lat, (int, float)) and lat >= 250.0:
                    flags.append(
                        {
                            "severity": "warning",
                            "code": "high_voice_latency",
                            "target": f"session_{sess.get('session_index', '?')}",
                            "message": f"voice latency {lat:.1f}ms >= 250ms",
                        }
                    )

        prefetch = self.hit_rates().get("prefetch")
        if prefetch and prefetch["total"] >= 5 and prefetch["hit_rate_pct"] < 50.0:
            flags.append(
                {
                    "severity": "info",
                    "code": "low_prefetch_hit_rate",
                    "target": "prefetch",
                    "message": f"{prefetch['hit_rate_pct']}% ({prefetch['hits']}/{prefetch['total']})",
                }
            )

        severity_order = {"critical": 0, "warning": 1, "info": 2}
        flags.sort(key=lambda item: severity_order.get(item["severity"], 3))
        return flags

    def reset(self) -> None:
        """Clear accumulated metrics, timeline, events, and lag while preserving active ops."""
        with self._lock:
            self._started_at = float(self._clock())
            self._stages.clear()
            self._incidents.clear()
            self._events.clear()
            self._timeline.clear()
            self._counters.clear()
            self._loop_lag_samples.clear()
            self._loop_lag_spikes.clear()
            self._loop_lag_count = 0
            self._loop_lag_max = 0.0
            self._loop_lag_over_100ms = 0
            self._loop_lag_over_500ms = 0

    def _nested_counters(self) -> dict[str, dict[str, int]]:
        with self._lock:
            ctrs = dict(self._counters)
        nested: dict[str, dict[str, int]] = {}
        for (cat, label), val in sorted(ctrs.items()):
            nested.setdefault(cat, {})[label] = val
        return nested

    def build_export_payload(
        self,
        *,
        runtime_use: dict[str, Any] | None = None,
        diagnostics: list[str] | None = None,
        sessions: list[dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Build the full sanitized JSON-serializable analytics report dictionary."""
        clock_now = float(self._clock()) if now is None else float(now)
        wall_now = float(self._wall_clock())
        with self._lock:
            uptime_s = round(max(0.0, clock_now - self._started_at), 2)
        diag_list = [str(line)[:200] for line in diagnostics] if diagnostics else []
        sess_list = list(sessions) if sessions else []
        runtime_dict = dict(runtime_use) if runtime_use else {}
        return {
            "schema_version": _SCHEMA_VERSION,
            "generated_at_utc": _utc_iso(wall_now),
            "uptime_seconds": uptime_s,
            "health_flags": self.compute_health_flags(
                runtime_use=runtime_dict,
                diagnostics=diag_list,
                sessions=sess_list,
                now=clock_now,
            ),
            "diagnostics": diag_list,
            "runtime": runtime_dict,
            "loop_lag": self.loop_lag_summary(),
            "sessions": sess_list,
            "active_operations": self.active_operations(now=clock_now),
            "hit_rates": self.hit_rates(),
            "stages": self.stage_summary(now=clock_now),
            "counters": self._nested_counters(),
            "timeline_minutes": self.timeline_summary(),
            "recent_incidents": self.recent_incidents(now=clock_now),
            "recent_events": self.recent_events(now=clock_now),
        }

    def export_json(
        self,
        *,
        runtime_use: dict[str, Any] | None = None,
        diagnostics: list[str] | None = None,
        sessions: list[dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> tuple[str, bytes, dict[str, Any]]:
        """Serialize the full analytics payload to UTF-8 JSON bytes with a safe filename."""
        payload = self.build_export_payload(
            runtime_use=runtime_use,
            diagnostics=diagnostics,
            sessions=sessions,
            now=now,
        )
        stamp = payload["generated_at_utc"].replace(":", "").replace("-", "")
        filename = f"tidalplayerexp-analytics-{stamp}.json"
        raw = json.dumps(payload, indent=2, sort_keys=False).encode("utf-8")
        return filename, raw, payload

    def _ratio_line(self, label: str, hit: int, miss: int) -> str | None:
        total = hit + miss
        if total <= 0:
            return None
        pct = (hit * 100.0) / total
        return f"{label}: {hit}/{total} ({pct:.0f}%)"

    def format_report(
        self,
        *,
        runtime_use: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> str:
        """Render a compact Discord-safe diagnostics report (always <= 1950 chars)."""
        clock_now = float(self._clock()) if now is None else float(now)
        with self._lock:
            uptime_s = max(0.0, clock_now - self._started_at)
            ctrs = dict(self._counters)
        active = self.active_operations(now=clock_now)
        stages = self.stage_summary(now=clock_now)
        incidents = self.recent_incidents(now=clock_now)
        lag = self.loop_lag_summary()
        flags = self.compute_health_flags(runtime_use=runtime_use, now=clock_now)

        lines: list[str] = [f"TidalPlayerExp Stats (uptime {_format_age(uptime_s)})"]

        if flags:
            flag_bits = [f"[{f['severity'].upper()}] {f['code']}:{f['target']}" for f in flags[:2]]
            lines.append("Health: " + " | ".join(flag_bits))

        if runtime_use:
            sess = runtime_use.get("sessions", 0)
            playing = runtime_use.get("playing", 0)
            paused = runtime_use.get("paused", 0)
            queued = runtime_use.get("queued", 0)
            lines.append(
                f"Live: sessions={sess} playing={playing} paused={paused} queued={queued} in_flight={len(active)}"
            )
            slots = []
            for key, label in (
                ("tidal_slots_in_use", "tidal"),
                ("ext_slots_in_use", "ext"),
                ("extractor_slots_in_use", "ytdlp"),
                ("batch_slots_in_use", "batch"),
                ("rec_slots_in_use", "rec"),
            ):
                if key in runtime_use:
                    slots.append(f"{label}={runtime_use[key]}")
            if slots:
                lines.append("Slots: " + " ".join(slots))
            caches = runtime_use.get("caches")
            if isinstance(caches, dict) and caches:
                lines.append("Caches: " + " ".join(f"{k}={v}" for k, v in caches.items()))
        else:
            lines.append(f"Live: in_flight={len(active)}")

        if lag["samples"] > 0:
            lines.append(
                f"LoopLag: p50={lag['p50_ms']}ms p95={lag['p95_ms']}ms max={lag['max_ms']}ms "
                f"(>100ms={lag['spikes_over_100ms']} >500ms={lag['spikes_over_500ms']})"
            )

        if active:
            lines.append("")
            lines.append("Active / Stuck Now:")
            for op in active[:6]:
                flag = " STUCK" if op["stuck"] else ""
                lines.append(
                    f"  {op['stage']}/{op['tag']} {_format_duration_ms(op['elapsed_seconds'])}{flag}"
                )

        if stages:
            lines.append("")
            lines.append("Stages (n | p50 | p95 | max | err/to/slow):")
            for st in stages[:12]:
                name = f"{st['stage']}/{st['tag']}"
                lines.append(
                    f"  {name[:28]:<28} {st['count']:>3} | "
                    f"{_format_duration_ms(st['p50_ms'] / 1000.0):>6} | "
                    f"{_format_duration_ms(st['p95_ms'] / 1000.0):>6} | "
                    f"{_format_duration_ms(st['max_ms'] / 1000.0):>6} | "
                    f"{st['errors']}/{st['timeouts']}/{st['slow']}"
                )

        ratio_parts: list[str] = []
        for cat_label, hit_key, miss_key in _HIT_RATE_SPECS:
            part = self._ratio_line(cat_label, ctrs.get(hit_key, 0), ctrs.get(miss_key, 0))
            if part is not None:
                ratio_parts.append(part)
        if ratio_parts:
            lines.append("")
            lines.append("Hit Rates:")
            for idx in range(0, len(ratio_parts), 2):
                lines.append("  " + "  |  ".join(ratio_parts[idx:idx + 2]))

        misc_parts: list[str] = []
        for key, label in (
            (("ffmpeg_mode", "copy"), "opus_copy"),
            (("ffmpeg_mode", "encode"), "opus_enc"),
            (("ffmpeg_mode", "retry_encode"), "opus_retry"),
            (("youtube_match", "upgraded"), "yt_upgraded"),
            (("youtube_match", "fallback"), "yt_direct"),
            (("youtube_match", "skipped"), "yt_skipped"),
            (("playback", "started"), "started"),
            (("playback", "failed"), "failed"),
            (("playback", "fallback_used"), "fb_used"),
        ):
            val = ctrs.get(key, 0)
            if val:
                misc_parts.append(f"{label}={val}")
        if misc_parts:
            lines.append("")
            lines.append("Counts: " + " ".join(misc_parts))

        if incidents:
            lines.append("")
            lines.append("Recent Slow / Error Incidents:")
            for inc in incidents[:8]:
                detail = f" ({inc['detail']})" if inc["detail"] else ""
                lines.append(
                    f"  -{_format_age(inc['age_seconds']):>5} {inc['stage']}/{inc['tag']} "
                    f"{inc['outcome']} {_format_duration_ms(inc['elapsed_seconds'])}{detail}"
                )

        if not stages and not incidents and not active:
            lines.append("")
            lines.append("No playback/provider activity recorded yet.")

        tip = "Tip: run 'setup stats export' for full downloadable JSON."
        max_body = _REPORT_CHAR_LIMIT - 10  # reserve space for triple-backtick fence
        body = "\n".join(lines)
        if len(body) + len(tip) + 2 <= max_body:
            body = f"{body}\n\n{tip}"
        elif len(body) > max_body:
            body = body[: max_body - 4].rstrip() + "\n..."
        return f"```text\n{body}\n```"


def track_optional(
    telemetry: PlaybackTelemetry | None,
    stage: str,
    tag: str = "default",
    *,
    slow_threshold: float | None = None,
) -> Any:
    """Return ``telemetry.track(...)`` when enabled or a zero-overhead nullcontext."""
    if telemetry is None:
        return nullcontext()
    return telemetry.track(stage, tag, slow_threshold=slow_threshold)
