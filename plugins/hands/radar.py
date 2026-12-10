"""Phase 2 Topic Radar persistence, Asia/Shanghai scheduler, and `[NO_UPDATE]` dedupe."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .session_store import (
    DEFAULT_MODEL_TIERS,
    ModelTier,
    compact_text,
    derive_title,
    sanitize_reply_scope,
    validate_topic_key,
)

STATE_RADAR_KV_KEY = "hands_radar_v1"
RADAR_TZ = ZoneInfo("Asia/Shanghai")

MAX_RADAR_TOPICS = 12
MIN_INTERVAL_MINUTES = 60
MAX_INTERVAL_MINUTES = 10_080  # 7 days
DEFAULT_RADAR_POLL_SECONDS = 30.0
MANUAL_RUN_COOLDOWN_SECONDS = 120.0
STAGGER_GAP_SECONDS = 15.0
MAX_CONSECUTIVE_FAILURES = 5
BASE_FAILURE_BACKOFF_SECONDS = 900.0  # 15 min
MAX_FAILURE_BACKOFF_SECONDS = 6 * 3600.0  # 6 hours
MAX_RADAR_KV_BYTES = 15_500  # Safely under PluginBus 16 KiB per-key KV ceiling.

ScheduleKind = Literal["interval", "daily", "weekly"]
TopicRunStatus = Literal["never", "updated", "no_update", "failed"]

_RUN_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)\Z")


def validate_schedule(
    schedule_kind: str,
    *,
    interval_minutes: int = 0,
    run_time: str = "",
    weekday: int | None = None,
) -> tuple[ScheduleKind, int, str, int | None]:
    """Validate and normalize schedule parameters for Topic Radar."""
    kind = str(schedule_kind or "").strip().lower()
    if kind == "interval":
        if isinstance(interval_minutes, bool) or not isinstance(interval_minutes, int):
            raise ValueError("interval_minutes must be an integer")
        if not (MIN_INTERVAL_MINUTES <= interval_minutes <= MAX_INTERVAL_MINUTES):
            raise ValueError(
                f"interval_minutes must be in [{MIN_INTERVAL_MINUTES}, {MAX_INTERVAL_MINUTES}]"
            )
        return "interval", interval_minutes, "", None

    if kind == "daily":
        rt = str(run_time or "").strip()
        if not _RUN_TIME_RE.fullmatch(rt):
            raise ValueError("daily schedule requires run_time in HH:MM (00:00-23:59)")
        return "daily", 0, rt, None

    if kind == "weekly":
        rt = str(run_time or "").strip()
        if not _RUN_TIME_RE.fullmatch(rt):
            raise ValueError("weekly schedule requires run_time in HH:MM (00:00-23:59)")
        if (
            weekday is None
            or isinstance(weekday, bool)
            or not isinstance(weekday, int)
            or not (0 <= weekday <= 6)
        ):
            raise ValueError("weekly schedule requires weekday 0 (Mon) through 6 (Sun)")
        return "weekly", 0, rt, weekday

    raise ValueError("schedule_kind must be interval, daily, or weekly")


def compute_next_run_at(
    schedule_kind: ScheduleKind,
    *,
    now: float,
    interval_minutes: int = 0,
    run_time: str = "",
    weekday: int | None = None,
) -> float:
    """Compute next scheduled run Unix timestamp deterministically in `Asia/Shanghai`."""
    cur = float(now)
    if schedule_kind == "interval":
        mins = max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, int(interval_minutes)))
        return cur + mins * 60.0

    match = _RUN_TIME_RE.fullmatch(str(run_time or "").strip())
    if match is None:
        raise ValueError("invalid run_time")
    hh, mm = int(match.group(1)), int(match.group(2))
    dt = datetime.fromtimestamp(cur, tz=RADAR_TZ)

    if schedule_kind == "daily":
        cand = dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= dt:
            cand = cand + timedelta(days=1)
        return cand.timestamp()

    # weekly: weekday 0=Mon..6=Sun
    target_wd = 0 if weekday is None else max(0, min(6, int(weekday)))
    days_ahead = (target_wd - dt.weekday()) % 7
    cand = (dt + timedelta(days=days_ahead)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    if cand <= dt:
        cand = cand + timedelta(days=7)
    return cand.timestamp()


def is_no_update_response(text: str) -> bool:
    """Return True when Hermes signals strictly `[NO_UPDATE]` (or empty output)."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return True
    stripped = cleaned.strip("`*_~ \t\r\n")
    if not stripped:
        return True
    first_line, _, rest = stripped.partition("\n")
    first_norm = first_line.strip("`*_~ \t")
    if not first_norm.upper().startswith("[NO_UPDATE]"):
        return False
    return not rest.strip() and len(first_norm) <= 240


def compute_content_hash(text: str) -> str:
    """Compute stable normalized digest for secondary content-hash dedupe."""
    norm = " ".join(str(text or "").lower().split()).strip()
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


@dataclass
class TopicSubscription:
    """Scheduled periodic Topic Radar entry stored in `hands_radar_v1`."""

    topic_key: str
    title: str
    goal: str
    schedule_kind: ScheduleKind = "daily"
    interval_minutes: int = 0
    run_time: str = "09:00"
    weekday: int | None = None
    model_tier: ModelTier = "standard"
    reply_scope: str = ""
    enabled: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0
    next_run_at: float = 0.0
    last_run_at: float = 0.0
    last_notified_at: float = 0.0
    last_status: TopicRunStatus = "never"
    last_summary: str = ""
    last_error: str = ""
    last_content_hash: str = ""
    run_count: int = 0
    update_count: int = 0
    consecutive_failures: int = 0

    def to_dict(self, *, running: bool = False) -> dict[str, Any]:
        return {
            "topic_key": self.topic_key,
            "title": self.title,
            "goal": self.goal,
            "schedule_kind": self.schedule_kind,
            "interval_minutes": self.interval_minutes,
            "run_time": self.run_time,
            "weekday": self.weekday,
            "model_tier": self.model_tier,
            "reply_scope": self.reply_scope,
            "enabled": self.enabled,
            "next_run_at": self.next_run_at,
            "last_run_at": self.last_run_at,
            "last_notified_at": self.last_notified_at,
            "last_status": self.last_status,
            "last_summary": self.last_summary,
            "last_error": self.last_error,
            "run_count": self.run_count,
            "update_count": self.update_count,
            "consecutive_failures": self.consecutive_failures,
            "running": bool(running),
        }

    def to_kv_dict(self, *, summary_limit: int = 240) -> dict[str, Any]:
        return {
            "topic_key": self.topic_key,
            "title": self.title,
            "goal": self.goal,
            "schedule_kind": self.schedule_kind,
            "interval_minutes": self.interval_minutes,
            "run_time": self.run_time,
            "weekday": self.weekday,
            "model_tier": self.model_tier,
            "reply_scope": self.reply_scope,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "next_run_at": self.next_run_at,
            "last_run_at": self.last_run_at,
            "last_notified_at": self.last_notified_at,
            "last_status": self.last_status,
            "last_summary": compact_text(self.last_summary, summary_limit),
            "last_error": self.last_error,
            "last_content_hash": self.last_content_hash,
            "run_count": self.run_count,
            "update_count": self.update_count,
            "consecutive_failures": self.consecutive_failures,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> TopicSubscription | None:
        if not isinstance(raw, dict):
            return None
        try:
            key = validate_topic_key(str(raw.get("topic_key") or ""))
        except ValueError:
            return None
        goal = str(raw.get("goal") or "").strip()[:800]
        if len(goal) < 2:
            return None
        raw_kind = str(raw.get("schedule_kind") or "daily")
        raw_interval = raw.get("interval_minutes", 0)
        raw_time = str(raw.get("run_time") or "")
        raw_wd = raw.get("weekday")
        try:
            skind, mins, rt, wd = validate_schedule(
                raw_kind,
                interval_minutes=int(raw_interval) if not isinstance(raw_interval, bool) else 0,
                run_time=raw_time,
                weekday=(
                    int(raw_wd) if raw_wd is not None and not isinstance(raw_wd, bool) else None
                ),
            )
        except (ValueError, TypeError):
            return None
        tier_raw = str(raw.get("model_tier") or "standard")
        tier: ModelTier = tier_raw if tier_raw in DEFAULT_MODEL_TIERS else "standard"  # type: ignore[assignment]
        st_raw = str(raw.get("last_status") or "never")
        last_status: TopicRunStatus = (
            st_raw if st_raw in {"never", "updated", "no_update", "failed"} else "never"  # type: ignore[assignment]
        )
        return cls(
            topic_key=key,
            title=derive_title(str(raw.get("title") or ""), goal, topic_key=key),
            goal=goal,
            schedule_kind=skind,
            interval_minutes=mins,
            run_time=rt,
            weekday=wd,
            model_tier=tier,
            reply_scope=sanitize_reply_scope(raw.get("reply_scope")),
            enabled=bool(raw.get("enabled", True)),
            created_at=float(raw.get("created_at") or 0.0),
            updated_at=float(raw.get("updated_at") or 0.0),
            next_run_at=float(raw.get("next_run_at") or 0.0),
            last_run_at=float(raw.get("last_run_at") or 0.0),
            last_notified_at=float(raw.get("last_notified_at") or 0.0),
            last_status=last_status,
            last_summary=compact_text(str(raw.get("last_summary") or ""), 240),
            last_error=compact_text(str(raw.get("last_error") or ""), 120),
            last_content_hash=str(raw.get("last_content_hash") or "")[:32],
            run_count=max(0, int(raw.get("run_count") or 0)),
            update_count=max(0, int(raw.get("update_count") or 0)),
            consecutive_failures=max(0, int(raw.get("consecutive_failures") or 0)),
        )


@dataclass
class TopicRadarStore:
    """In-memory + KV-serializable Topic Radar registry (`hands_radar_v1`)."""

    max_topics: int = MAX_RADAR_TOPICS
    topics: dict[str, TopicSubscription] = field(default_factory=dict)

    def load_from_dict(self, raw: Any) -> None:
        self.topics.clear()
        if not isinstance(raw, dict):
            return
        for item in raw.get("topics") or []:
            sub = TopicSubscription.from_dict(item)
            if sub is not None and len(self.topics) < self.max_topics:
                self.topics[sub.topic_key] = sub

    def export_dict(self) -> dict[str, Any]:
        payload = {
            "version": 1,
            "topics": [t.to_kv_dict(summary_limit=240) for t in self.ordered_topics()],
        }
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) <= MAX_RADAR_KV_BYTES:
            return payload
        # Compact summaries if total approaches PluginBus 16 KiB KV ceiling.
        return {
            "version": 1,
            "topics": [t.to_kv_dict(summary_limit=80) for t in self.ordered_topics()],
        }

    def would_exceed_kv_budget(self, candidate: TopicSubscription) -> bool:
        trial = dict(self.topics)
        trial[candidate.topic_key] = candidate
        ordered = sorted(
            trial.values(),
            key=lambda r: (not r.enabled, r.next_run_at, r.topic_key),
        )
        payload = {
            "version": 1,
            "topics": [t.to_kv_dict(summary_limit=80) for t in ordered],
        }
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return len(encoded) > MAX_RADAR_KV_BYTES

    def ordered_topics(self) -> list[TopicSubscription]:
        return sorted(
            self.topics.values(),
            key=lambda r: (not r.enabled, r.next_run_at, r.topic_key),
        )

    def upsert(
        self,
        *,
        topic_key: str,
        goal: str,
        title: str = "",
        schedule_kind: str = "daily",
        interval_minutes: int = 0,
        run_time: str = "09:00",
        weekday: int | None = None,
        model_tier: ModelTier = "standard",
        reply_scope: str | None = None,
        enabled: bool | None = None,
        now: float | None = None,
    ) -> TopicSubscription:
        ts = time.time() if now is None else float(now)
        key = validate_topic_key(topic_key)
        clean_goal = str(goal or "").strip()
        if len(clean_goal) < 2 or len(clean_goal) > 800:
            raise ValueError("goal must be between 2 and 800 characters")
        skind, mins, rt, wd = validate_schedule(
            schedule_kind,
            interval_minutes=interval_minutes,
            run_time=run_time,
            weekday=weekday,
        )
        tier: ModelTier = model_tier if model_tier in DEFAULT_MODEL_TIERS else "standard"
        existing = self.topics.get(key)
        if existing is None and len(self.topics) >= self.max_topics:
            raise ValueError(f"max radar topics ({self.max_topics}) reached")

        eff_enabled = True if enabled is None else bool(enabled)
        if existing is not None and enabled is None:
            eff_enabled = existing.enabled

        if reply_scope is not None:
            eff_scope = sanitize_reply_scope(reply_scope)
        elif existing is not None:
            eff_scope = existing.reply_scope
        else:
            eff_scope = ""

        next_run = compute_next_run_at(
            skind, now=ts, interval_minutes=mins, run_time=rt, weekday=wd
        )
        eff_title = derive_title(
            title or (existing.title if existing is not None else ""),
            clean_goal,
            topic_key=key,
        )

        candidate = TopicSubscription(
            topic_key=key,
            title=eff_title,
            goal=clean_goal,
            schedule_kind=skind,
            interval_minutes=mins,
            run_time=rt,
            weekday=wd,
            model_tier=tier,
            reply_scope=eff_scope,
            enabled=eff_enabled,
            created_at=existing.created_at if existing is not None else ts,
            updated_at=ts,
            next_run_at=next_run,
            last_run_at=existing.last_run_at if existing is not None else 0.0,
            last_notified_at=existing.last_notified_at if existing is not None else 0.0,
            last_status=existing.last_status if existing is not None else "never",
            last_summary=existing.last_summary if existing is not None else "",
            last_error="" if eff_enabled else (existing.last_error if existing is not None else ""),
            last_content_hash=existing.last_content_hash if existing is not None else "",
            run_count=existing.run_count if existing is not None else 0,
            update_count=existing.update_count if existing is not None else 0,
            consecutive_failures=(
                0 if eff_enabled else (existing.consecutive_failures if existing is not None else 0)
            ),
        )
        if self.would_exceed_kv_budget(candidate):
            raise ValueError("radar state exceeds KV storage budget; shorten topic goals")
        self.topics[key] = candidate
        return candidate

    def toggle(
        self,
        topic_key: str,
        *,
        enabled: bool,
        now: float | None = None,
    ) -> TopicSubscription | None:
        ts = time.time() if now is None else float(now)
        key = validate_topic_key(topic_key)
        sub = self.topics.get(key)
        if sub is None:
            return None
        sub.enabled = bool(enabled)
        sub.updated_at = ts
        if sub.enabled:
            sub.consecutive_failures = 0
            sub.last_error = ""
            sub.next_run_at = compute_next_run_at(
                sub.schedule_kind,
                now=ts,
                interval_minutes=sub.interval_minutes,
                run_time=sub.run_time,
                weekday=sub.weekday,
            )
        return sub

    def delete(self, topic_key: str) -> bool:
        key = validate_topic_key(topic_key)
        return self.topics.pop(key, None) is not None

    def due_topics(
        self,
        now: float,
        *,
        running_keys: set[str] | frozenset[str] = frozenset(),
    ) -> list[TopicSubscription]:
        cur = float(now)
        due = [
            sub
            for sub in self.topics.values()
            if sub.enabled
            and sub.topic_key not in running_keys
            and sub.next_run_at > 0.0
            and sub.next_run_at <= cur
        ]
        due.sort(key=lambda r: (r.next_run_at, r.topic_key))
        return due

    def record_success(
        self,
        topic_key: str,
        *,
        updated: bool,
        summary: str = "",
        content_hash: str = "",
        now: float | None = None,
    ) -> TopicSubscription | None:
        ts = time.time() if now is None else float(now)
        sub = self.topics.get(topic_key)
        if sub is None:
            return None
        sub.run_count += 1
        sub.last_run_at = ts
        sub.updated_at = ts
        sub.consecutive_failures = 0
        sub.last_error = ""
        if updated:
            sub.update_count += 1
            sub.last_notified_at = ts
            sub.last_status = "updated"
            sub.last_summary = compact_text(summary, 240)
            if content_hash:
                sub.last_content_hash = content_hash[:32]
        else:
            sub.last_status = "no_update"
        sub.next_run_at = compute_next_run_at(
            sub.schedule_kind,
            now=ts,
            interval_minutes=sub.interval_minutes,
            run_time=sub.run_time,
            weekday=sub.weekday,
        )
        return sub

    def record_failure(
        self,
        topic_key: str,
        *,
        error: str,
        now: float | None = None,
    ) -> tuple[TopicSubscription | None, bool]:
        """Record failure with exponential backoff; auto-pause at 5 consecutive failures."""
        ts = time.time() if now is None else float(now)
        sub = self.topics.get(topic_key)
        if sub is None:
            return None, False
        sub.run_count += 1
        sub.last_run_at = ts
        sub.updated_at = ts
        sub.last_status = "failed"
        sub.last_error = compact_text(error, 120)
        sub.consecutive_failures += 1

        auto_paused = False
        if sub.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            sub.enabled = False
            auto_paused = True
        else:
            backoff = min(
                MAX_FAILURE_BACKOFF_SECONDS,
                BASE_FAILURE_BACKOFF_SECONDS * (2 ** (sub.consecutive_failures - 1)),
            )
            normal_next = compute_next_run_at(
                sub.schedule_kind,
                now=ts,
                interval_minutes=sub.interval_minutes,
                run_time=sub.run_time,
                weekday=sub.weekday,
            )
            if sub.schedule_kind != "interval":
                sub.next_run_at = min(normal_next, ts + backoff)
            else:
                capped_normal = min(normal_next, ts + MAX_FAILURE_BACKOFF_SECONDS)
                sub.next_run_at = max(ts + backoff, capped_normal)
        return sub, auto_paused

    def context_items(self, *, limit: int = 6) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for sub in self.ordered_topics()[: max(1, int(limit))]:
            out.append(
                {
                    "key": sub.topic_key,
                    "title": compact_text(sub.title, 28),
                    "enabled": sub.enabled,
                    "schedule": (
                        f"every {sub.interval_minutes}m"
                        if sub.schedule_kind == "interval"
                        else (
                            f"daily {sub.run_time}"
                            if sub.schedule_kind == "daily"
                            else f"weekly d{sub.weekday} {sub.run_time}"
                        )
                    ),
                    "last_status": sub.last_status,
                }
            )
        return out
