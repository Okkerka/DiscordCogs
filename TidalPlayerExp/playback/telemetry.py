"""Zero-dependency, bounded, secret-safe runtime telemetry for TidalPlayerExp."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import logging
import re
import threading
import time
from typing import Any

log = logging.getLogger("red.tidalplayerexp.telemetry")

_MAX_STAGES = 64
_MAX_SAMPLES = 200
_MAX_COUNTERS = 64
_MAX_INCIDENTS = 25
_REPORT_CHAR_LIMIT = 1950

_SAFE_LABEL_RE = re.compile(r"[^a-z0-9_.-]+")
_SAFE_DETAIL_RE = re.compile(r"[^A-Za-z0-9_.-]+")

_SLOW_THRESHOLDS: dict[str, float] = {
    "resolve": 8.0,
    "ffmpeg_prime": 5.0,
    "ffmpeg_create": 10.0,
    "track_prepare": 10.0,
    "youtube_metadata": 5.0,
    "youtube_match": 4.0,
    "tidal_api": 5.0,
    "extractor_child": 10.0,
    "recommendations": 8.0,
    "import_collection": 30.0,
    "controller_refresh": 4.0,
}
_DEFAULT_SLOW_THRESHOLD = 6.0


def _safe_label(value: object, limit: int = 32) -> str:
    """Normalize metric labels to bounded safe identifiers (never user/URL data)."""
    if not isinstance(value, str):
        return "unknown"
    cleaned = _SAFE_LABEL_RE.sub("_", value.strip().lower()).strip("_.-")
    return cleaned[:limit] or "unknown"


def _safe_detail(value: object, limit: int = 48) -> str:
    """Normalize short error-type details without retaining raw exception text."""
    if not isinstance(value, str):
        return ""
    cleaned = _SAFE_DETAIL_RE.sub("_", value.strip()).strip("_.-")
    return cleaned[:limit]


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


@dataclass(slots=True)
class _StageStats:
    samples: deque[float] = field(default_factory=lambda: deque(maxlen=_MAX_SAMPLES))
    ok: int = 0
    error: int = 0
    timeout: int = 0
    cancelled: int = 0
    slow: int = 0
    total_seconds: float = 0.0
    max_seconds: float = 0.0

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
    stage: str
    tag: str
    outcome: str
    elapsed_seconds: float
    detail: str


class PlaybackTelemetry:
    """In-memory bounded latency, error, ratio, and stuck-operation tracker."""

    __slots__ = (
        "_lock",
        "_clock",
        "_started_at",
        "_next_op_id",
        "_stages",
        "_in_flight",
        "_incidents",
        "_counters",
    )

    def __init__(self, *, clock: Any = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._started_at: float = float(clock())
        self._next_op_id: int = 1
        self._stages: dict[tuple[str, str], _StageStats] = {}
        self._in_flight: dict[int, _ActiveOp] = {}
        self._incidents: deque[_Incident] = deque(maxlen=_MAX_INCIDENTS)
        self._counters: dict[tuple[str, str], int] = {}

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
        threshold = (
            float(slow_threshold)
            if slow_threshold is not None and slow_threshold > 0
            else _SLOW_THRESHOLDS.get(safe_stage, _DEFAULT_SLOW_THRESHOLD)
        )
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
            elapsed = max(0.0, finished_at - started_at)
            is_slow = elapsed >= threshold and outcome != "cancelled"
            self._record(safe_stage, safe_tag, outcome, elapsed, is_slow, finished_at, detail)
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

    def _record(
        self,
        stage: str,
        tag: str,
        outcome: str,
        elapsed: float,
        is_slow: bool,
        finished_at: float,
        detail: str,
    ) -> None:
        key = (stage, tag)
        with self._lock:
            stats = self._stages.get(key)
            if stats is None:
                if len(self._stages) >= _MAX_STAGES:
                    return
                stats = _StageStats()
                self._stages[key] = stats
            if outcome == "ok":
                stats.ok += 1
            elif outcome == "timeout":
                stats.timeout += 1
            elif outcome == "error":
                stats.error += 1
            elif outcome == "cancelled":
                stats.cancelled += 1
            if is_slow:
                stats.slow += 1
            if outcome != "cancelled":
                stats.samples.append(elapsed)
                stats.total_seconds += elapsed
                if elapsed > stats.max_seconds:
                    stats.max_seconds = elapsed
            if outcome in ("timeout", "error") or is_slow:
                self._incidents.append(
                    _Incident(finished_at, stage, tag, outcome, elapsed, detail)
                )

    def incr(self, category: str, label: str, amount: int = 1) -> None:
        """Increment a bounded low-cardinality counter."""
        if amount == 0:
            return
        key = (_safe_label(category), _safe_label(label))
        with self._lock:
            if key not in self._counters and len(self._counters) >= _MAX_COUNTERS:
                return
            self._counters[key] = self._counters.get(key, 0) + amount

    def counters(self) -> dict[tuple[str, str], int]:
        """Return a snapshot copy of all counters."""
        with self._lock:
            return dict(self._counters)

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

    def stage_summary(self) -> list[dict[str, Any]]:
        """Return per-stage percentile latency and outcome counts."""
        with self._lock:
            snapshot = [
                (stage, tag, list(stats.samples), stats.count, stats.max_seconds, stats.error, stats.timeout, stats.slow)
                for (stage, tag), stats in self._stages.items()
            ]
        summary: list[dict[str, Any]] = []
        for stage, tag, samples, count, max_s, errors, timeouts, slow in snapshot:
            ordered = sorted(samples)
            summary.append(
                {
                    "stage": stage,
                    "tag": tag,
                    "count": count,
                    "p50_ms": round(_percentile(ordered, 0.50) * 1000.0, 1),
                    "p95_ms": round(_percentile(ordered, 0.95) * 1000.0, 1),
                    "max_ms": round(max_s * 1000.0, 1),
                    "errors": errors,
                    "timeouts": timeouts,
                    "slow": slow,
                }
            )
        summary.sort(key=lambda item: (item["timeouts"] + item["errors"] + item["slow"], item["p95_ms"], item["count"]), reverse=True)
        return summary

    def recent_incidents(self, now: float | None = None) -> list[dict[str, Any]]:
        """Return recent slow/timeout/error incidents, newest first."""
        clock_now = float(self._clock()) if now is None else float(now)
        with self._lock:
            incidents = list(reversed(self._incidents))
        return [
            {
                "age_seconds": max(0.0, clock_now - inc.occurred_at),
                "stage": inc.stage,
                "tag": inc.tag,
                "outcome": inc.outcome,
                "elapsed_seconds": inc.elapsed_seconds,
                "detail": inc.detail,
            }
            for inc in incidents
        ]

    def reset(self) -> None:
        """Clear accumulated metrics and incidents while preserving active in-flight ops."""
        with self._lock:
            self._started_at = float(self._clock())
            self._stages.clear()
            self._incidents.clear()
            self._counters.clear()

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
        stages = self.stage_summary()
        incidents = self.recent_incidents(now=clock_now)

        lines: list[str] = [f"TidalPlayerExp Stats (uptime {_format_age(uptime_s)})"]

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
        for cat_label, hit_key, miss_key in (
            ("prefetch", ("prefetch", "hit"), ("prefetch", "miss")),
            ("search", ("cache", "search_hit"), ("cache", "search_miss")),
            ("rec_search", ("cache", "rec_search_hit"), ("cache", "rec_search_miss")),
            ("track", ("cache", "track_hit"), ("cache", "track_miss")),
            ("isrc", ("cache", "isrc_hit"), ("cache", "isrc_miss")),
            ("lastfm", ("cache", "lastfm_hit"), ("cache", "lastfm_miss")),
        ):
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

        body = "\n".join(lines)
        max_body = _REPORT_CHAR_LIMIT - 10  # reserve space for triple-backtick fence
        if len(body) > max_body:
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
