"""Schema DDL, protocols, config, and pure helpers for ShareResonanceEngine."""

from __future__ import annotations

import logging
import re
import sys
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import Message
from .modules.base import sanitize_sensor_text
from .vector_codec import supports_kwarg
from .world_experience import ENGAGEMENT_SOCIAL_RECOVERY
from .world_state import _check_no_prewritten_speech

log = logging.getLogger("hakimi")

_FACADE_MODULE_NAME = f"{__package__}.share_resonance" if __package__ else "share_resonance"


def _facade_attr(name: str, default: Any) -> Any:
    """Resolve a module-level symbol through ``hakimi.share_resonance`` for monkeypatch safety."""
    mod = sys.modules.get(_FACADE_MODULE_NAME)
    if mod is None:
        return default
    return getattr(mod, name, default)


_TABLE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS pending_shares (
      id TEXT PRIMARY KEY,
      dedupe_key TEXT UNIQUE,
      target_scope TEXT NOT NULL,
      is_owner INTEGER NOT NULL DEFAULT 0 CHECK(is_owner IN (0,1)),
      status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','delivered','expired','dismissed')),
      score REAL NOT NULL DEFAULT 0.0,
      novelty REAL NOT NULL DEFAULT 0.5,
      created_at REAL NOT NULL,
      expires_at REAL NOT NULL,
      delivered_at REAL,
      topic_key TEXT NOT NULL DEFAULT '',
      source_event_id TEXT NOT NULL DEFAULT '',
      payload_blob BLOB NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS share_engagement (
      target_scope TEXT PRIMARY KEY,
      last_shared_at REAL NOT NULL DEFAULT 0.0,
      last_engaged_at REAL NOT NULL DEFAULT 0.0,
      streak INTEGER NOT NULL DEFAULT 0,
      ignore_streak INTEGER NOT NULL DEFAULT 0,
      boost REAL NOT NULL DEFAULT 0.0,
      updated_at REAL NOT NULL DEFAULT 0.0
    )
    """,
)

_INDEX_STATEMENTS: tuple[str, ...] = (
    """
    CREATE INDEX IF NOT EXISTS idx_pending_shares_scope_status
      ON pending_shares(target_scope, status, expires_at, score DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pending_shares_expires
      ON pending_shares(expires_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pending_shares_topic_owner_status
      ON pending_shares(topic_key, is_owner, status, expires_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pending_shares_event_owner_status
      ON pending_shares(source_event_id, is_owner, status)
    """,
)

SCHEMA_STATEMENTS: tuple[str, ...] = _TABLE_STATEMENTS + _INDEX_STATEMENTS

_FALLBACK_INTENT_NOTE = "刚看到与近期聊过话题相关的新见闻，顺势自然分享一下"
_STRIP_NOTE_CHARS_RE = re.compile(r"[“”「」『』\"'\n\r\t]+")
_STRIP_PERSONA_RE = re.compile(r"(?:喵[～~]?|\[role=|\[cq:|</untrusted)", re.IGNORECASE)


@runtime_checkable
class EmbeddingClientProtocol(Protocol):
    async def embed_one(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_QUERY",
        budget_lane: str = "proactive",
        subject: str = "share_resonance",
        purpose: str = "share_resonance",
    ) -> bytes | None: ...


@runtime_checkable
class OwnerMemoryProtocol(Protocol):
    async def probe_resonance(
        self,
        query_text: str,
        query_vector: bytes | None = None,
        *,
        limit: int = 2,
        now: float | None = None,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class DualMemoryProtocol(Protocol):
    async def probe_resonance(
        self,
        message: Message,
        query_text: str,
        query_vector: bytes | None = None,
        *,
        limit: int = 2,
        now: float | None = None,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class OwnerCloudMemoryProtocol(Protocol):
    def probe_resonance(
        self,
        query_text: str,
        query_vector: bytes | None = None,
        *,
        limit: int = 2,
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class ResonanceConfig:
    """Tunable thresholds, weights, cooldowns, and feedback loop bounds."""

    resonance_weight: float = 0.72
    novelty_weight: float = 0.28
    owner_threshold: float = 0.42
    group_threshold: float = 0.54
    share_ttl_seconds: float = 24 * 3600.0
    routine_share_ttl_seconds: float = 6 * 3600.0
    group_topic_cooldown_seconds: float = 6 * 3600.0
    max_targets_per_topic: int = 1
    max_group_targets_per_topic: int = 1
    ticket_ttl_seconds: float = 3600.0
    owner_base_cooldown_seconds: float = 30 * 60.0
    group_base_cooldown_seconds: float = 45 * 60.0
    min_cooldown_factor: float = 0.65
    max_cooldown_factor: float = 2.5
    boost_positive_step: float = 0.05
    boost_negative_step: float = 0.06
    boost_max: float = 0.15
    boost_min: float = -0.20
    engagement_window_seconds: float = 15 * 60.0
    ignore_grace_seconds: float = 20 * 60.0
    engagement_battery_recovery: float = ENGAGEMENT_SOCIAL_RECOVERY
    max_probe_groups: int = 16
    max_memories_per_target: int = 2


def _row_str(row: Any, key: str) -> str:
    try:
        val = row[key]
    except (KeyError, IndexError, TypeError):
        return ""
    return str(val or "")


def _remember_bounded_ts(
    bucket: dict[str, float],
    key: str,
    now_mono: float,
    *,
    max_size: int = 256,
    ttl_seconds: float = 300.0,
) -> None:
    if not key:
        return
    cutoff = now_mono - ttl_seconds
    stale = [k for k, v in bucket.items() if v < cutoff]
    for k in stale:
        bucket.pop(k, None)
    bucket.pop(key, None)
    bucket[key] = now_mono
    while len(bucket) > max_size:
        bucket.pop(next(iter(bucket)))


def _is_recent_ts(
    bucket: dict[str, float],
    key: str,
    now_mono: float,
    *,
    ttl_seconds: float = 300.0,
) -> bool:
    seen = bucket.get(key)
    if seen is None:
        return False
    if (now_mono - seen) > ttl_seconds:
        bucket.pop(key, None)
        return False
    return True


def _zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


_supports_kwarg = supports_kwarg


def _clamp01(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN
        return default
    return max(0.0, min(1.0, num))


def _seal_context(target_scope: str, share_id: str) -> str:
    return f"share-resonance:{target_scope}:{share_id}"


def _safe_intent_note(title: str, settings: Any) -> str:
    sanitize_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)
    strip_note_re = _facade_attr("_STRIP_NOTE_CHARS_RE", _STRIP_NOTE_CHARS_RE)
    strip_persona_re = _facade_attr("_STRIP_PERSONA_RE", _STRIP_PERSONA_RE)
    check_fn = _facade_attr("_check_no_prewritten_speech", _check_no_prewritten_speech)
    fallback = _facade_attr("_FALLBACK_INTENT_NOTE", _FALLBACK_INTENT_NOTE)
    clean = sanitize_fn(title, settings, max_tokens=24)
    clean = strip_note_re.sub(" ", clean)
    clean = strip_persona_re.sub("", clean)
    clean = " ".join(clean.split()).strip(" :：-—")
    if clean:
        candidate = f"刚看到和之前聊过话题相关的新内容（{clean[:48]}），自然顺嘴分享一下"
        try:
            check_fn(candidate)
            return candidate
        except ValueError:
            pass
    return fallback
