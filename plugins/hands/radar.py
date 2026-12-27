"""Phase 2 Topic Radar persistence, Asia/Shanghai scheduler, and `[NO_UPDATE]` dedupe."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from hakimi_plugin_sdk.hands_results import hands_failure_flags

from .session_store import (
    DEFAULT_MODEL_TIERS,
    ModelTier,
    compact_text,
    derive_title,
    detect_sensitive_goal,
    history_excerpt,
    is_group_reply_scope,
    sanitize_reply_scope,
    trim_kv_text,
    validate_topic_key,
)

STATE_RADAR_KV_KEY = "hands_radar_v1"
RADAR_FORMAT_VERSION = 2
# A masked row still needs a version for pause/delete. Keep it opaque even
# for predictable titles and require a fresh status read on plugin restart.
_EDIT_KEY = secrets.token_bytes(32)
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
MAX_RADAR_KV_BYTES = 15_500  # Configuration budget. Runtime metadata can use the Hands 64 KiB slot.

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
    planner_owned: bool = False
    enabled: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0
    next_run_at: float = 0.0
    last_run_at: float = 0.0
    last_notified_at: float = 0.0
    last_status: TopicRunStatus = "never"
    last_summary: str = ""
    last_error: str = ""
    not_submitted: bool = False
    last_content_hash: str = ""
    run_count: int = 0
    update_count: int = 0
    consecutive_failures: int = 0

    def mark_notified(self, now: float, content_hash: str) -> None:
        self.last_notified_at = now
        if content_hash:
            self.last_content_hash = content_hash[:32]

    def configuration(self) -> dict[str, Any]:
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
            "planner_owned": self.planner_owned,
            "enabled": self.enabled,
        }

    def edit_revision(self) -> str:
        # Counters, errors, and run times change during routine background work.
        raw = json.dumps(self.configuration(), ensure_ascii=False).encode()
        return hmac.digest(_EDIT_KEY, raw, "sha256").hex()[:24]

    def sensitive_reason(self) -> str | None:
        return detect_sensitive_goal(self.goal) or detect_sensitive_goal(self.title)

    def to_dict(self, *, running: bool = False) -> dict[str, Any]:
        row = {
            **self.configuration(),
            "next_run_at": self.next_run_at,
            "last_run_at": self.last_run_at,
            "last_notified_at": self.last_notified_at,
            "last_status": self.last_status,
            "last_summary": self.last_summary,
            "last_error": self.last_error,
            **({"not_submitted": True} if self.not_submitted else {}),
            "run_count": self.run_count,
            "update_count": self.update_count,
            "consecutive_failures": self.consecutive_failures,
            "running": bool(running),
        }
        if self.sensitive_reason():
            # Historical titles and reports may include a copy of the goal.
            row.update(
                goal="[已隐去]", title="[已隐去]", last_summary="", last_error="", editable=False
            )
        return row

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
            **({"planner_owned": True} if self.planner_owned else {}),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "next_run_at": self.next_run_at,
            "last_run_at": self.last_run_at,
            "last_notified_at": self.last_notified_at,
            "last_status": self.last_status,
            "last_summary": compact_text(self.last_summary, summary_limit),
            "last_error": self.last_error,
            **({"not_submitted": True} if self.not_submitted else {}),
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
            planner_owned=raw.get("planner_owned") is True and not raw.get("reply_scope"),
            enabled=bool(raw.get("enabled", True)),
            created_at=float(raw.get("created_at") or 0.0),
            updated_at=float(raw.get("updated_at") or 0.0),
            next_run_at=float(raw.get("next_run_at") or 0.0),
            last_run_at=float(raw.get("last_run_at") or 0.0),
            last_notified_at=float(raw.get("last_notified_at") or 0.0),
            last_status=last_status,
            last_summary=history_excerpt(str(raw.get("last_summary") or ""), 240),
            last_error=history_excerpt(str(raw.get("last_error") or ""), 120),
            not_submitted=raw.get("not_submitted") is True,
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
                if raw.get("version") != RADAR_FORMAT_VERSION:
                    sub.planner_owned = False
                    if is_group_reply_scope(sub.reply_scope):
                        # Old upserts could move a subscription without replacing the
                        # previous audience's title or briefing. Retain its job and timing.
                        sub.title = derive_title("", sub.goal, topic_key=sub.topic_key)
                        sub.last_summary = sub.last_error = sub.last_content_hash = ""
                if sub.sensitive_reason():
                    sub.enabled = False
                self.topics[sub.topic_key] = sub

    @staticmethod
    def _snapshot(ordered: list[TopicSubscription]) -> tuple[dict[str, Any], bool]:
        topics = [t.to_kv_dict(summary_limit=240) for t in ordered]
        payload = {
            "version": RADAR_FORMAT_VERSION,
            "topics": topics,
        }
        # A subscription can grow after admission when it acquires a summary,
        # a dedupe hash or an error. Keep the schedule, hash and audience intact.
        fits = trim_kv_text(
            payload,
            MAX_RADAR_KV_BYTES,
            (topics, "last_summary", 80),
            (topics, "last_summary", 0),
            # Preserve compact result codes even when summaries need trimming.
            (topics, "last_error", 32),
        )
        return payload, fits

    def export_dict(self) -> dict[str, Any]:
        return self._snapshot(self.ordered_topics())[0]

    def would_exceed_kv_budget(self, candidate: TopicSubscription) -> bool:
        trial = dict(self.topics)
        trial[candidate.topic_key] = candidate
        ordered = sorted(
            trial.values(),
            key=lambda r: (not r.enabled, r.next_run_at, r.topic_key),
        )
        _, fits = self._snapshot(ordered)
        if fits:
            return False
        # Measure the original subscription footprint without accumulated
        # counters, hashes and timestamps. Keep these intact in the real export.
        initial = [
            TopicSubscription(
                **sub.configuration(),
                created_at=sub.created_at,
                updated_at=sub.created_at,
                next_run_at=sub.next_run_at,
            )
            for sub in ordered
        ]
        return not self._snapshot(initial)[1]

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
        planner_owned: bool = False,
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

        # An explicit admin move may keep the schedule, never the old audience's brief.
        if existing is not None and (
            existing.reply_scope != eff_scope
            or existing.planner_owned != planner_owned
            or existing.sensitive_reason()
        ):
            existing = None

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
            planner_owned=planner_owned,
            enabled=eff_enabled,
            created_at=existing.created_at if existing is not None else ts,
            updated_at=ts,
            next_run_at=next_run,
            last_run_at=existing.last_run_at if existing is not None else 0.0,
            last_notified_at=existing.last_notified_at if existing is not None else 0.0,
            last_status=existing.last_status if existing is not None else "never",
            last_summary=existing.last_summary if existing is not None else "",
            last_error=existing.last_error if existing is not None else "",
            not_submitted=existing.not_submitted if existing is not None else False,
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
        # Like an upsert, an explicit toggle supersedes pending results for
        # the previous subscription even when both share the same timestamp.
        sub = replace(sub, enabled=bool(enabled), updated_at=ts)
        if sub.enabled:
            sub.consecutive_failures = 0
            sub.next_run_at = compute_next_run_at(
                sub.schedule_kind,
                now=ts,
                interval_minutes=sub.interval_minutes,
                run_time=sub.run_time,
                weekday=sub.weekday,
            )
        self.topics[key] = sub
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
        notified: bool = True,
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
        sub.not_submitted = False
        if updated:
            sub.update_count += 1
            sub.last_status = "updated"
            sub.last_summary = history_excerpt(summary, 240)
            if notified:
                sub.mark_notified(ts, content_hash)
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
        not_submitted: bool = False,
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
        sub.last_error = history_excerpt(error, 120)
        sub.not_submitted = not_submitted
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
                    "title": "[已隐去]" if sub.sensitive_reason() else compact_text(sub.title, 28),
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
                    "last_status": (
                        "unconfirmed"
                        if hands_failure_flags(sub.last_error, not_submitted=sub.not_submitted).get(
                            "result_unconfirmed"
                        )
                        else sub.last_status
                    ),
                }
            )
        return out
