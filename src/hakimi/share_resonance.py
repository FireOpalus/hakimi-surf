"""Reverse Semantic Resonance Engine & Spontaneous Sharing Urge.

When Hakimi encounters a public experience (e.g. Bilibili video, Minecraft milestone),
this engine probes each eligible audience strictly ONE-WAY:
- Verified Owner target: probes Owner memory + Owner DM dual_memory + Owner cloud memory.
- Each active public group G: probes ONLY group G's own dual_memory — NEVER Owner memory
  and NEVER any other group's memory.

Matched resonance thoughts are Vault-sealed at rest (bound cryptographically to
``(target_scope, share_id)``) in ``pending_shares`` and either enqueued promptly on the
clean untainted ``origin="resonance"`` channel or kept warm for ``pop_due_shares`` /
``pending_for_context`` ("念念不忘"). Positive and negative audience replies drive the
"捧场正循环" engagement feedback loop in ``share_engagement``.
"""

from __future__ import annotations

import asyncio
import hmac as hmac
import inspect as inspect
import logging as logging
import re as re
import time as time
import uuid as uuid
from collections.abc import Callable
from dataclasses import dataclass as dataclass
from datetime import datetime as datetime
from typing import Any
from typing import Protocol as Protocol
from typing import runtime_checkable as runtime_checkable
from zoneinfo import ZoneInfo as ZoneInfo
from zoneinfo import ZoneInfoNotFoundError as ZoneInfoNotFoundError

from .memory_client import MemoryServiceClient
from .memory_client import MemoryServiceError as MemoryServiceError
from .models import Message as Message
from .modules.base import sanitize_sensor_text as sanitize_sensor_text
from .security import Rejected as Rejected
from .security import redact_secrets as redact_secrets
from .share_resonance_dispatch import _ShareResonanceDispatchMixin
from .share_resonance_engagement import _ShareResonanceEngagementMixin
from .share_resonance_lifecycle import _ShareResonanceLifecycleMixin
from .share_resonance_probe import _ShareResonanceProbeMixin
from .share_resonance_schema import (
    _FALLBACK_INTENT_NOTE,
    _INDEX_STATEMENTS,
    _STRIP_NOTE_CHARS_RE,
    _STRIP_PERSONA_RE,
    _TABLE_STATEMENTS,
    SCHEMA_STATEMENTS,
    DualMemoryProtocol,
    EmbeddingClientProtocol,
    OwnerCloudMemoryProtocol,
    OwnerMemoryProtocol,
    ResonanceConfig,
    _clamp01,
    _is_recent_ts,
    _remember_bounded_ts,
    _row_str,
    _safe_intent_note,
    _seal_context,
    _supports_kwarg,
    _zone,
    log,
)
from .share_resonance_store import _ShareResonanceStoreMixin
from .social import (
    RecipientResolver as RecipientResolver,
)
from .social import (
    is_verified_owner_scope as is_verified_owner_scope,
)
from .social import (
    owner_binding as owner_binding,
)
from .social import (
    owner_target as owner_target,
)
from .social import (
    owner_target_scope as owner_target_scope,
)
from .social_policy import (
    DEFAULT_GROUP_COOLDOWN_SECONDS as DEFAULT_GROUP_COOLDOWN_SECONDS,
)
from .social_policy import (
    SocialProactivePolicy as SocialProactivePolicy,
)
from .social_speak import resolve_social_message as resolve_social_message
from .vector_codec import supports_kwarg as supports_kwarg
from .world_experience import (
    ENGAGEMENT_SOCIAL_RECOVERY as ENGAGEMENT_SOCIAL_RECOVERY,
)
from .world_experience import (
    SOCIAL_LOW as SOCIAL_LOW,
)
from .world_state import _check_no_prewritten_speech as _check_no_prewritten_speech

__all__ = [
    "DualMemoryProtocol",
    "EmbeddingClientProtocol",
    "OwnerCloudMemoryProtocol",
    "OwnerMemoryProtocol",
    "ResonanceConfig",
    "SCHEMA_STATEMENTS",
    "ShareResonanceEngine",
    "_FALLBACK_INTENT_NOTE",
    "_INDEX_STATEMENTS",
    "_STRIP_NOTE_CHARS_RE",
    "_STRIP_PERSONA_RE",
    "_TABLE_STATEMENTS",
    "_clamp01",
    "_is_recent_ts",
    "_remember_bounded_ts",
    "_row_str",
    "_safe_intent_note",
    "_seal_context",
    "_supports_kwarg",
    "_zone",
    "log",
]


class ShareResonanceEngine(
    _ShareResonanceDispatchMixin,
    _ShareResonanceLifecycleMixin,
    _ShareResonanceStoreMixin,
    _ShareResonanceEngagementMixin,
    _ShareResonanceProbeMixin,
):
    """Reverse semantic resonance prober, pending share vault, and engagement loop."""

    def __init__(
        self,
        service: Any,
        *,
        embedder: Any = None,
        owner_memory: Any = None,
        dual_memory: Any = None,
        owner_cloud_memory: Any = None,
        memory_client: MemoryServiceClient | None = None,
        clock: Callable[[], float] | None = None,
        config: ResonanceConfig | None = None,
    ) -> None:
        self.service = service
        self.s = service.s
        self.store = service.store
        self._embedder = embedder
        self._owner_memory = owner_memory
        self._dual_memory = dual_memory
        self._owner_cloud_memory = owner_cloud_memory
        self._memory_client = memory_client
        self.clock: Callable[[], float] = clock or getattr(
            getattr(service, "world_state", None), "clock", time.time
        )
        self.config = config or ResonanceConfig()
        self.ready = False
        self._init_lock = asyncio.Lock()
        self._in_flight_loaded: dict[str, float] = {}
        self._recently_dismissed_by_event: dict[str, float] = {}

    async def initialize(self) -> None:
        """Create/migrate pending_shares and share_engagement tables in the main SQLite store."""
        async with self._init_lock:
            if self.ready:
                return
            async with self.store.transaction():
                for stmt in _TABLE_STATEMENTS:
                    await self.store.db.execute(stmt)
                cols = {
                    str(row["name"])
                    for row in await self.store.all("PRAGMA table_info(pending_shares)")
                }
                for col_name, col_decl in (
                    ("topic_key", "TEXT NOT NULL DEFAULT ''"),
                    ("source_event_id", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if col_name not in cols:
                        await self.store.db.execute(
                            f"ALTER TABLE pending_shares ADD COLUMN {col_name} {col_decl}"
                        )
                for stmt in _INDEX_STATEMENTS:
                    await self.store.db.execute(stmt)
            self.ready = True

    async def _ensure_ready(self) -> None:
        if not self.ready:
            await self.initialize()

    def _can_redistribute(self, experience: dict[str, Any]) -> bool:
        """Check whether a source can be shared without a verified destination.

        Legacy bundles retain the event type but no original audience. A result
        that requires a reply scope must stay out of automatic sharing, even
        when a ticket was already queued for a different group.
        """
        world = getattr(self.service, "world_state", None)
        allowed = getattr(world, "public_event_filter", None)
        return allowed is None or allowed(
            experience.get("source", ""), experience.get("event_type", ""), {}
        )

    # ------------------------------------------------------------------
    # Duck-typed collaborator resolution
    # ------------------------------------------------------------------

    def _get_embedder(self) -> Any:
        if self._embedder is not None:
            return self._embedder
        emb = getattr(self.service, "embedder", None)
        if emb is not None:
            return emb
        ai = getattr(self.service, "ai", None)
        if ai is not None:
            return getattr(ai, "embeddings", None) or getattr(ai, "embedder", None)
        return None

    def _get_owner_memory(self) -> Any:
        if self._owner_memory is not None:
            return self._owner_memory
        om = getattr(self.service, "owner_memory", None)
        if om is not None:
            return om
        hub = getattr(self.service, "memory_hub", None)
        return getattr(hub, "owner_memory", None) if hub is not None else None

    def _get_dual_memory(self) -> Any:
        if self._dual_memory is not None:
            return self._dual_memory
        sessions = getattr(self.service, "sessions", None)
        return getattr(sessions, "dual", None) if sessions is not None else None

    def _get_owner_cloud_memory(self) -> Any:
        if self._owner_cloud_memory is not None:
            return self._owner_cloud_memory
        return getattr(self.service, "cloud_memory", None)

    def _get_memory_client(self) -> MemoryServiceClient | None:
        if self._memory_client is not None:
            return self._memory_client
        mc = getattr(self.service, "memory_client", None)
        return mc if isinstance(mc, MemoryServiceClient) else None
