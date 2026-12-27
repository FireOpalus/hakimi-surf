"""Plugin-to-kernel domain bridges: world, memory, ledger, chat, KV state, node relay, and hooks."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from ..attention import classify_attention
from ..config import Settings
from ..memory_client import MemoryServiceError
from ..models import AudioRef, FileRef, ImageRef, Message
from ..modules.actions import reject_reason
from ..modules.base import sanitize_sensor_text
from ..rich_message_parser import extract_bili_links
from ..runtime_services import signal_queue_wakeup
from ..security import Rejected, clean_text, safe_output
from ..world_state import IntentTicketCreate
from .protocol import (
    _ACTION_NAME_RE,
    _CODE_RE,
    _EVENT_TYPE_RE,
    _LEGACY_KV_VALUE_BYTES,
    _MAX_KV_KEYS_PER_PLUGIN,
    _MAX_KV_VALUE_BYTES,
    _MAX_NODE_BRIDGE_INFLIGHT,
    _NODE_BRIDGE_PLUGIN_ACTIONS,
    _PLUGIN_MEDIA_TOKEN_RE,
    _SELF_RECALL_ALLOWED_PLUGINS,
    _SELF_RECALL_MAX_LIMIT,
    _SELF_RECALL_MAX_QUERY_CHARS,
    _SELF_RECALL_STATIC_DOMAINS,
    _STATE_KEY_RE,
    _VALID_INBOUND_ATTENTION_REASONS,
    _VAULT_KV_PREFIX,
    _WORLD_EVENT_SELF_MAX_LIST_ITEMS,
    PLUGIN_MEDIA_PREFIX,
    RESERVED_CHAT_PLATFORMS,
    _sanitize_payload,
    _scrub_json_secrets,
    _scrub_text_secrets,
    _secret_candidates,
)
from .proxy import _PluginSession

log = logging.getLogger("hakimi")

_MC_DISPATCH_GOAL_RPC_TIMEOUT = 50.0
_MAX_UNAVAILABLE_ACTIONS_PER_STATUS = 64
_WORLD_EVENT_CONTROL_KEYS = frozenset(
    {
        "write_ledger",
        "ttl_seconds",
        "due_at",
        "dedupe_key",
        "business_key",
        "target_module",
    }
)
_LEDGER_COMPACT_KEYS = ("topic", "title", "reason", "summary", "reply_scope")

_CORE_FRAME_TYPES = frozenset(
    {
        "ping",
        "pong",
        "plugin.hello",
        "rpc.result",
        "ai.budget_check",
        "ai.screen",
        "ai.generate",
        "ai.video_analyze",
        "node.call",
        "state.get",
        "state.set",
        "state.delete",
        "ledger.consume",
        "self.recall",
        "world.event",
        "chat.inbound",
        "owner.notify",
        "plugin.status",
        "world.activity",
        "world.reaction",
    }
)


@dataclass(frozen=True)
class StateFallbackOutcome:
    """Result returned by a `StateFallbackProvider.load_fallback` callback."""

    found: bool
    value: Any = None
    error: str | None = None


@dataclass(frozen=True)
class StateFallbackProvider:
    """Generic per-plugin state fallback and KV lifecycle hooks for `plugin_bus`."""

    plugin_id: str
    load_fallback: (
        Callable[[Any, _PluginSession, str], Awaitable[StateFallbackOutcome | None]] | None
    ) = None
    on_state_set: Callable[[Any, _PluginSession, str, Any], Awaitable[None]] | None = None
    on_state_delete: Callable[[Any, _PluginSession, str], Awaitable[bool]] | None = None
    max_kv_value_bytes: int | None = None
    filter_stored_state: Callable[[Any, str, Any], Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.plugin_id, str) or not self.plugin_id.strip():
            raise ValueError("plugin_id must be a non-empty string")
        for attr in ("load_fallback", "on_state_set", "on_state_delete", "filter_stored_state"):
            cb = getattr(self, attr)
            if cb is not None and not callable(cb):
                raise TypeError(f"StateFallbackProvider.{attr} must be callable or None")
        if self.max_kv_value_bytes is not None and (
            isinstance(self.max_kv_value_bytes, bool)
            or not isinstance(self.max_kv_value_bytes, int)
            or self.max_kv_value_bytes <= 0
        ):
            raise ValueError("max_kv_value_bytes must be a positive integer or None")


@dataclass(frozen=True)
class DomainFrameSpec:
    """Registration entry for a plugin-specific domain frame routed through `PluginBus`."""

    frame_type: str
    handler: Callable[[Any, _PluginSession, dict[str, Any]], Awaitable[None]]
    owner_plugin_id: str | None = None
    reply_on_backpressure: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.frame_type, str) or not self.frame_type.strip():
            raise ValueError("frame_type must be a non-empty string")
        if self.frame_type in _CORE_FRAME_TYPES:
            raise ValueError(f"frame_type {self.frame_type!r} collides with a core bus frame")
        if not callable(self.handler):
            raise TypeError("DomainFrameSpec.handler must be callable")
        if self.owner_plugin_id is not None and (
            not isinstance(self.owner_plugin_id, str) or not self.owner_plugin_id.strip()
        ):
            raise ValueError("owner_plugin_id must be a non-empty string or None")


@dataclass(frozen=True)
class OwnerChatPolicy:
    """Host policy for an action bound to its originating conversation."""

    requires_delivery: bool = True
    accepts_attachments: bool = False


@dataclass(frozen=True)
class DomainHook:
    """Generic per-plugin domain extension bundle registered with `PluginBus`."""

    plugin_id: str
    frame_handlers: tuple[DomainFrameSpec, ...] = ()
    state_fallback: StateFallbackProvider | None = None
    on_world_event: (
        Callable[[Any, _PluginSession, str, dict[str, Any], dict[str, Any]], Awaitable[None]] | None
    ) = None
    activity_handlers: dict[
        str, Callable[[Any, _PluginSession, dict[str, Any], float], Awaitable[None]]
    ] = field(default_factory=dict)
    allowed_budget_lanes: frozenset[str] = frozenset()
    node_response_sanitizer: Callable[[Any, _PluginSession, str, dict[str, Any]], Any] | None = None
    on_session_close: Callable[[Any, _PluginSession], None] | None = None
    # A trusted host hook can withhold directed results from both public event buses.
    allow_public_event: Callable[[Any, str, dict[str, Any]], bool] | None = None
    project_public_event: (
        Callable[[str, str, dict[str, Any]], tuple[str, dict[str, Any]] | None] | None
    ) = None
    # Older peers may mix private fields into shared sensors and context.read.
    legacy_public_sensor: Callable[[dict[str, Any]], str] | None = None
    legacy_public_context: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    owner_chat_policy: Callable[[str, dict[str, Any]], OwnerChatPolicy] | None = None
    # State writes drain independently of world events. Capture a local guard
    # before queueing, so later writes can revoke a pending event's delivery.
    world_event_guard: (
        Callable[[Any, _PluginSession, dict[str, Any]], Callable[[], bool] | None] | None
    ) = None

    def __post_init__(self) -> None:
        if not isinstance(self.plugin_id, str) or not self.plugin_id.strip():
            raise ValueError("plugin_id must be a non-empty string")
        if self.state_fallback is not None:
            if not isinstance(self.state_fallback, StateFallbackProvider):
                raise TypeError("state_fallback must be a StateFallbackProvider or None")
            if self.state_fallback.plugin_id != self.plugin_id:
                raise ValueError("state_fallback.plugin_id must match DomainHook.plugin_id")
        for spec in self.frame_handlers:
            if not isinstance(spec, DomainFrameSpec):
                raise TypeError("frame_handlers entries must be DomainFrameSpec instances")
        for kind, cb in self.activity_handlers.items():
            if not isinstance(kind, str) or not kind.strip():
                raise ValueError("activity_handlers keys must be non-empty strings")
            if not callable(cb):
                raise TypeError(f"activity_handlers[{kind!r}] must be callable")
        for attr in (
            "on_world_event",
            "node_response_sanitizer",
            "on_session_close",
            "allow_public_event",
            "project_public_event",
            "legacy_public_sensor",
            "legacy_public_context",
            "owner_chat_policy",
            "world_event_guard",
        ):
            cb = getattr(self, attr)
            if cb is not None and not callable(cb):
                raise TypeError(f"DomainHook.{attr} must be callable or None")


_DEFAULT_DOMAIN_HOOKS: dict[str, DomainHook] = {}
_DEFAULT_STATE_FALLBACKS: dict[str, StateFallbackProvider] = {}


def register_default_domain_hook(hook: DomainHook) -> None:
    """Register or replace a process-default `DomainHook` for `hook.plugin_id`."""
    if not isinstance(hook, DomainHook):
        raise TypeError("hook must be a DomainHook instance")
    _DEFAULT_DOMAIN_HOOKS[hook.plugin_id] = hook


def unregister_default_domain_hook(plugin_id: str) -> None:
    """Remove a process-default `DomainHook` by plugin ID."""
    _DEFAULT_DOMAIN_HOOKS.pop(str(plugin_id or "").strip(), None)


def get_default_domain_hooks() -> dict[str, DomainHook]:
    """Return a shallow copy of registered process-default `DomainHook` entries."""
    return dict(_DEFAULT_DOMAIN_HOOKS)


def register_default_state_fallback(provider: StateFallbackProvider) -> None:
    """Register or replace a process-default `StateFallbackProvider`."""
    if not isinstance(provider, StateFallbackProvider):
        raise TypeError("provider must be a StateFallbackProvider instance")
    _DEFAULT_STATE_FALLBACKS[provider.plugin_id] = provider


def unregister_default_state_fallback(plugin_id: str) -> None:
    """Remove a process-default `StateFallbackProvider` by plugin ID."""
    _DEFAULT_STATE_FALLBACKS.pop(str(plugin_id or "").strip(), None)


def get_default_state_fallbacks() -> dict[str, StateFallbackProvider]:
    """Return a shallow copy of registered process-default `StateFallbackProvider` entries."""
    return dict(_DEFAULT_STATE_FALLBACKS)


__all__ = [
    "DomainFrameSpec",
    "DomainHook",
    "PluginBusDomainBridgeMixin",
    "StateFallbackOutcome",
    "StateFallbackProvider",
    "get_default_domain_hooks",
    "get_default_state_fallbacks",
    "register_default_domain_hook",
    "register_default_state_fallback",
    "unregister_default_domain_hook",
    "unregister_default_state_fallback",
]


class PluginBusDomainBridgeMixin:
    """Mixin bridging remote plugin frames to kernel world/memory/ledger/state/node domains."""

    if TYPE_CHECKING:
        s: Settings
        store: Any
        service: Any
        clock: Callable[[], float]
        notify_cooldown: float
        notify_limit: int
        _notify_history: dict[str, deque[float]]
        _sessions: dict[str, _PluginSession]

        def _all_secrets(self) -> list[str]: ...

        def _max_frame_bytes(self) -> int: ...

        async def _send_frame(self, session: _PluginSession, payload: dict[str, Any]) -> None: ...

    def _instance_domain_hooks(self) -> dict[str, DomainHook]:
        return self.__dict__.setdefault("_domain_hooks", {})

    def _instance_state_fallbacks(self) -> dict[str, StateFallbackProvider]:
        return self.__dict__.setdefault("_state_fallbacks", {})

    def _suppressed_hooks(self) -> set[str]:
        return self.__dict__.setdefault("_suppressed_default_hooks", set())

    def _suppressed_fallbacks(self) -> set[str]:
        return self.__dict__.setdefault("_suppressed_default_fallbacks", set())

    def register_domain_hook(self, hook: DomainHook) -> None:
        """Register or replace a per-bus `DomainHook` for `hook.plugin_id`."""
        if not isinstance(hook, DomainHook):
            raise TypeError("hook must be a DomainHook instance")
        self._suppressed_hooks().discard(hook.plugin_id)
        self._instance_domain_hooks()[hook.plugin_id] = hook

    def unregister_domain_hook(self, plugin_id: str) -> None:
        """Remove a per-bus `DomainHook` (and suppress any default hook for `plugin_id`)."""
        key = str(plugin_id or "").strip()
        if not key:
            return
        self._instance_domain_hooks().pop(key, None)
        self._suppressed_hooks().add(key)

    def register_state_fallback(self, provider: StateFallbackProvider) -> None:
        """Register or replace a per-bus `StateFallbackProvider` for `provider.plugin_id`."""
        if not isinstance(provider, StateFallbackProvider):
            raise TypeError("provider must be a StateFallbackProvider instance")
        self._suppressed_fallbacks().discard(provider.plugin_id)
        self._instance_state_fallbacks()[provider.plugin_id] = provider

    def unregister_state_fallback(self, plugin_id: str) -> None:
        """Remove a per-bus `StateFallbackProvider` (and suppress defaults for `plugin_id`)."""
        key = str(plugin_id or "").strip()
        if not key:
            return
        self._instance_state_fallbacks().pop(key, None)
        self._suppressed_fallbacks().add(key)

    def _effective_domain_hooks(self) -> dict[str, DomainHook]:
        hooks: dict[str, DomainHook] = {}
        if getattr(self, "_use_default_hooks", True):
            suppressed = self._suppressed_hooks()
            for pid, hook in _DEFAULT_DOMAIN_HOOKS.items():
                if pid not in suppressed:
                    hooks[pid] = hook
        hooks.update(self._instance_domain_hooks())
        return hooks

    def _get_domain_hook(self, plugin_id: str) -> DomainHook | None:
        inst = self._instance_domain_hooks().get(plugin_id)
        if inst is not None:
            return inst
        if getattr(self, "_use_default_hooks", True) and plugin_id not in self._suppressed_hooks():
            return _DEFAULT_DOMAIN_HOOKS.get(plugin_id)
        return None

    def _get_state_fallback(self, plugin_id: str) -> StateFallbackProvider | None:
        inst_fb = self._instance_state_fallbacks().get(plugin_id)
        if inst_fb is not None:
            return inst_fb
        inst_hook = self._instance_domain_hooks().get(plugin_id)
        if inst_hook is not None and inst_hook.state_fallback is not None:
            return inst_hook.state_fallback
        if not getattr(self, "_use_default_hooks", True):
            return None
        if plugin_id not in self._suppressed_fallbacks():
            default_fb = _DEFAULT_STATE_FALLBACKS.get(plugin_id)
            if default_fb is not None:
                return default_fb
        if plugin_id not in self._suppressed_hooks():
            default_hook = _DEFAULT_DOMAIN_HOOKS.get(plugin_id)
            if default_hook is not None and default_hook.state_fallback is not None:
                return default_hook.state_fallback
        return None

    def _resolve_domain_frame_spec(self, frame_type: str) -> DomainFrameSpec | None:
        for hook in self._effective_domain_hooks().values():
            for spec in hook.frame_handlers:
                if spec.frame_type == frame_type:
                    return spec
        return None

    def _resolve_activity_handler(
        self, kind: str
    ) -> tuple[str, Callable[[Any, _PluginSession, dict[str, Any], float], Awaitable[None]]] | None:
        for hook in self._effective_domain_hooks().values():
            cb = hook.activity_handlers.get(kind)
            if cb is not None:
                return hook.plugin_id, cb
        return None

    def _plugin_allows_budget_lane(self, plugin_id: str, lane: str) -> bool:
        hook = self._get_domain_hook(plugin_id)
        return hook is not None and lane in hook.allowed_budget_lanes

    def owner_chat_policy(
        self, source: str, action: str, args: dict[str, Any]
    ) -> OwnerChatPolicy | None:
        hook = self._get_domain_hook(source)
        if hook is None or hook.owner_chat_policy is None:
            return None
        return hook.owner_chat_policy(action, args)

    def allows_public_event(self, source: str, event_type: str, payload: dict[str, Any]) -> bool:
        hook = self._get_domain_hook(source)
        if hook is None or hook.allow_public_event is None:
            return True
        return hook.allow_public_event(self, event_type, payload)

    def filtered_event_sources(self) -> tuple[str, ...]:
        return tuple(
            name
            for name, hook in self._effective_domain_hooks().items()
            if hook.allow_public_event is not None or hook.project_public_event is not None
        )

    def project_public_event(
        self, source: str, event_type: str, summary: str, payload: dict[str, Any]
    ) -> tuple[str, dict[str, Any]] | None:
        hook = self._get_domain_hook(source)
        if hook is None or hook.project_public_event is None:
            return summary, payload
        return hook.project_public_event(event_type, summary, payload)

    def all_secrets(self) -> list[str]:
        """Return all configured and runtime secret values for redaction inside hooks."""
        return self._all_secrets()

    async def send_frame(self, session: _PluginSession, payload: dict[str, Any]) -> None:
        """Send a JSON frame to `session` (public helper for registered `DomainHook`s)."""
        await self._send_frame(session, payload)

    async def table_exists(self, table_name: str) -> bool:
        """Check whether a SQLite table exists in the primary store."""
        return await self._table_exists(table_name)

    def _parse_world_event_controls(
        self, frame: dict[str, Any], raw_payload: dict[str, Any]
    ) -> tuple[bool, str | None]:
        """Parse top-level control fields with legacy payload fallback for `world.event`."""
        raw_write_ledger = frame.get("write_ledger")
        if raw_write_ledger is not None and not isinstance(raw_write_ledger, bool):
            raise Rejected("plugin_invalid_schema")
        payload_write_ledger = raw_payload.get("write_ledger")
        if raw_write_ledger is None and payload_write_ledger is not None:
            if not isinstance(payload_write_ledger, bool):
                raise Rejected("plugin_invalid_schema")
            want_write_ledger = payload_write_ledger
        else:
            want_write_ledger = raw_write_ledger is True

        raw_key = (
            frame.get("business_key")
            or frame.get("dedupe_key")
            or raw_payload.get("business_key")
            or raw_payload.get("dedupe_key")
        )
        clean_key = (
            sanitize_sensor_text(str(raw_key), self.s, max_tokens=40)[:128]
            if isinstance(raw_key, str) and raw_key.strip()
            else None
        )
        return want_write_ledger, clean_key

    async def _post_world_event_ledger(
        self,
        session: _PluginSession,
        *,
        frame: dict[str, Any],
        raw_payload: dict[str, Any],
        clean_payload: dict[str, Any],
        clean_type: str,
        clean_key: str | None,
        importance: str,
        raw_summary: str,
    ) -> None:
        ledger = getattr(self.service, "event_ledger", None)
        if ledger is None or not hasattr(ledger, "post"):
            return
        safe_summary = _scrub_text_secrets(raw_summary, _secret_candidates(self._all_secrets()))
        due_at = frame.get("due_at")
        if due_at is None:
            due_at = raw_payload.get("due_at")
        if due_at is not None and (
            isinstance(due_at, bool)
            or not isinstance(due_at, int | float)
            or not math.isfinite(float(due_at))
        ):
            due_at = None

        raw_ttl = frame.get("ttl_seconds")
        if raw_ttl is None:
            raw_ttl = raw_payload.get("ttl_seconds")
        ttl_seconds: float | None = None
        if (
            raw_ttl is not None
            and not isinstance(raw_ttl, bool)
            and isinstance(raw_ttl, int | float)
            and math.isfinite(float(raw_ttl))
        ):
            ttl_seconds = max(300.0, min(float(raw_ttl), 7 * 86400.0))

        raw_target_mod = frame.get("target_module") or clean_payload.get("target_module")
        target_module = (
            sanitize_sensor_text(str(raw_target_mod), self.s, max_tokens=16)[:64].strip()
            if isinstance(raw_target_mod, str) and raw_target_mod.strip()
            else ""
        )
        ledger_payload: dict[str, Any] = {
            k: v for k, v in clean_payload.items() if k not in _WORLD_EVENT_CONTROL_KEYS
        }
        encoded_lp = json.dumps(ledger_payload, ensure_ascii=False, separators=(",", ":"))
        if len(encoded_lp) > 960:
            ledger_payload = {
                k: (v[:120] if isinstance(v, str) and k != "reply_scope" else v)
                for k in _LEDGER_COMPACT_KEYS
                if k in ledger_payload
                for v in (ledger_payload[k],)
            }
            compact_encoded = json.dumps(ledger_payload, ensure_ascii=False, separators=(",", ":"))
            if len(compact_encoded) > 960:
                ledger_payload = {}

        # Remote plugins are untrusted: event_ledger entries written via the bus are
        # always scoped to safe public visibility.
        post_kwargs: dict[str, Any] = {
            "payload": ledger_payload,
            "target_module": target_module,
            "dedupe_key": clean_key,
            "due_at": float(due_at) if due_at is not None else None,
            "visibility": "public",
            "wake_planner": importance == "high" or due_at is not None,
        }
        if ttl_seconds is not None:
            post_kwargs["ttl_seconds"] = ttl_seconds
        try:
            await ledger.post(session.plugin_id, clean_type, safe_summary, **post_kwargs)
        except ValueError as exc:
            log.warning(
                "event=plugin_ledger_post_rejected plugin=%s event_type=%s err=%s",
                session.plugin_id,
                clean_type,
                exc,
            )

    def _resolve_self_domain_scope(
        self,
        plugin_id: str,
        *,
        strict_recall: bool = False,
    ) -> str | None:
        """Derive host-pinned Self memory domain_scope exclusively from `session.plugin_id`."""
        pid = str(plugin_id or "").strip()
        if pid == "minecraft":
            raw_scope = getattr(self.s, "mc_memory_domain_scope", "minecraft:server:main")
            return str(raw_scope or "minecraft:server:main").strip() or "minecraft:server:main"
        if pid in _SELF_RECALL_STATIC_DOMAINS:
            return _SELF_RECALL_STATIC_DOMAINS[pid]
        if strict_recall:
            return None
        return pid or None

    def _sanitize_world_event_string_list(
        self,
        sources: tuple[Any, ...],
        *,
        max_items: int,
        max_tokens: int,
        max_chars: int,
    ) -> list[str]:
        candidates = _secret_candidates(self._all_secrets())
        out: list[str] = []
        for raw_seq in sources:
            if not isinstance(raw_seq, list | tuple):
                continue
            for item in raw_seq:
                if not isinstance(item, str):
                    continue
                scrubbed = _scrub_text_secrets(clean_text(item), candidates)
                cleaned = sanitize_sensor_text(scrubbed, self.s, max_tokens=max_tokens)[
                    :max_chars
                ].strip()
                if cleaned and cleaned not in out:
                    out.append(cleaned)
                    if len(out) >= max_items:
                        return out
        return out

    async def _record_world_event_owner_recap(
        self,
        session: _PluginSession,
        *,
        frame: dict[str, Any],
        raw_payload: dict[str, Any] | None = None,
        clean_type: str,
        clean_key: str | None,
        raw_summary: str,
    ) -> None:
        has_owner = bool(self.s.owner_qq_id or getattr(self.s, "social_owner_bindings", None))
        payload_dict = raw_payload if isinstance(raw_payload, dict) else {}
        now = self.clock()
        raw_topic = frame.get("chronicle_topic")
        topic_arg = raw_topic if isinstance(raw_topic, str) and raw_topic.strip() else None
        raw_ctext = frame.get("chronicle_text")
        chronicle_text_arg = raw_ctext if isinstance(raw_ctext, str) and raw_ctext.strip() else None
        raw_cdedupe = frame.get("chronicle_dedupe_key")
        chronicle_dedupe_arg = (
            sanitize_sensor_text(raw_cdedupe, self.s, max_tokens=40)[:128].strip()
            if isinstance(raw_cdedupe, str) and raw_cdedupe.strip()
            else None
        )
        effective_recap_key = chronicle_dedupe_arg or clean_key
        raw_tags = frame.get("chronicle_tags")
        clean_tags: list[str] = []
        if isinstance(raw_tags, list | tuple):
            for raw_tag in raw_tags:
                if not isinstance(raw_tag, str):
                    continue
                clean_tag = sanitize_sensor_text(clean_text(raw_tag), self.s, max_tokens=10)[
                    :24
                ].strip()
                if clean_tag and clean_tag not in clean_tags:
                    clean_tags.append(clean_tag)
                    if len(clean_tags) >= 6:
                        break
        if session.plugin_id not in clean_tags:
            clean_tags = clean_tags[:5] + [session.plugin_id]

        tainted_by_owner = bool(
            frame.get("tainted_by_owner") is True or payload_dict.get("tainted_by_owner") is True
        )
        raw_lineage = frame.get("lineage_id")
        if not (isinstance(raw_lineage, str) and raw_lineage.strip()):
            raw_lineage = payload_dict.get("lineage_id")
        clean_lineage_id = (
            sanitize_sensor_text(clean_text(raw_lineage), self.s, max_tokens=24)[:96].strip()
            if isinstance(raw_lineage, str) and raw_lineage.strip()
            else None
        )
        raw_category = frame.get("self_category")
        if not (isinstance(raw_category, str) and raw_category.strip()):
            raw_category = payload_dict.get("self_category")
        clean_self_category = (
            sanitize_sensor_text(clean_text(raw_category), self.s, max_tokens=12)[:32].strip()
            if isinstance(raw_category, str) and raw_category.strip()
            else "experience"
        ) or "experience"

        clean_participants = self._sanitize_world_event_string_list(
            (
                frame.get("participants"),
                payload_dict.get("participants"),
                payload_dict.get("players"),
            ),
            max_items=_WORLD_EVENT_SELF_MAX_LIST_ITEMS,
            max_tokens=12,
            max_chars=32,
        )
        clean_chats = self._sanitize_world_event_string_list(
            (
                frame.get("chat_highlights"),
                payload_dict.get("chat_highlights"),
            ),
            max_items=_WORLD_EVENT_SELF_MAX_LIST_ITEMS,
            max_tokens=48,
            max_chars=140,
        )
        raw_pub = frame.get("public_summary")
        if not (isinstance(raw_pub, str) and raw_pub.strip()):
            raw_pub = payload_dict.get("public_summary")
        if not (isinstance(raw_pub, str) and raw_pub.strip()):
            raw_pub = payload_dict.get("patrol_summary")
        clean_public_summary: str | None = None
        if isinstance(raw_pub, str) and raw_pub.strip():
            try:
                scrubbed_pub = safe_output(clean_text(raw_pub), self._all_secrets(), limit=360)
            except Rejected:
                scrubbed_pub = ""
            if scrubbed_pub:
                clean_public_summary = (
                    sanitize_sensor_text(scrubbed_pub, self.s, max_tokens=140)[:360].strip() or None
                )

        domain_scope = (
            self._resolve_self_domain_scope(session.plugin_id, strict_recall=False)
            or session.plugin_id
        )
        source_id_val = f"plugin:{session.plugin_id}:{effective_recap_key or clean_type}"
        has_explicit_self_fields = any(
            frame.get(k) is not None or payload_dict.get(k) is not None
            for k in (
                "self_category",
                "public_summary",
                "participants",
                "chat_highlights",
                "lineage_id",
            )
        )
        is_self_domain = (
            session.plugin_id in _SELF_RECALL_ALLOWED_PLUGINS
        ) or has_explicit_self_fields
        memory_hub = getattr(self.service, "memory_hub", None)
        if (
            memory_hub is not None
            and hasattr(memory_hub, "record_self_experience")
            and not tainted_by_owner
            and is_self_domain
        ):
            visibility_tier = (
                "self_social" if (clean_participants or clean_chats) else "self_personal"
            )
            await memory_hub.record_self_experience(
                session.plugin_id,
                topic_arg or clean_type,
                chronicle_text_arg or raw_summary,
                event_type=clean_type,
                domain_scope=domain_scope,
                visibility_tier=visibility_tier,
                raw_summary=raw_summary,
                category=clean_self_category,
                tags=clean_tags,
                participants=clean_participants,
                chat_highlights=clean_chats,
                public_summary=clean_public_summary,
                project_to_public=bool(clean_public_summary),
                tainted_by_owner=False,
                lineage_id=clean_lineage_id,
                dedupe_key=effective_recap_key,
                write_recap=has_owner,
                recap_platform=session.plugin_id,
                now=now,
            )
            return

        if not has_owner:
            return
        if memory_hub is not None and hasattr(memory_hub, "record_experience"):
            await memory_hub.record_experience(
                session.plugin_id,
                raw_summary,
                visibility="owner_private",
                event_type=clean_type,
                dedupe_key=effective_recap_key,
                write_recap=True,
                recap_platform=session.plugin_id,
                write_ledger=False,
                chronicle_topic=topic_arg,
                chronicle_text=chronicle_text_arg,
                chronicle_tags=clean_tags,
                chronicle_source_id=source_id_val,
                now=now,
            )
            return

        try:
            scrubbed = safe_output(clean_text(raw_summary), self._all_secrets(), limit=260)
        except Rejected:
            scrubbed = ""
        clean_recap = sanitize_sensor_text(scrubbed, self.s, max_tokens=90) if scrubbed else ""
        if not clean_recap:
            return
        identity = getattr(self.service, "identity", None)
        if identity is not None and hasattr(identity, "record_owner_recap"):
            identity.record_owner_recap(
                session.plugin_id,
                clean_recap,
                now=now,
                private_owner=True,
            )

    async def _handle_self_recall(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        req_id = frame.get("id")
        if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
            raise Rejected("plugin_invalid_schema")
        if "sensors" not in session.scopes:
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "plugin_scope_rejected",
                },
            )
            raise Rejected("plugin_scope_rejected")
        # HARD SECURITY RULE: derive domain_scope exclusively on the host from session.plugin_id.
        # NEVER trust any domain_scope / caller_domain / include_all_domains sent by the plugin.
        verified_domain = self._resolve_self_domain_scope(session.plugin_id, strict_recall=True)
        if verified_domain is None:
            log.warning(
                "event=plugin_self_recall_rejected plugin=%s reason=unauthorized_plugin",
                session.plugin_id,
            )
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "plugin_scope_rejected",
                },
            )
            raise Rejected("plugin_scope_rejected")

        raw_query = frame.get("query", "")
        if raw_query is not None and not isinstance(raw_query, str):
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "invalid_self_recall_query",
                },
            )
            return
        clean_query = sanitize_sensor_text(clean_text(raw_query or ""), self.s, max_tokens=80)[
            :_SELF_RECALL_MAX_QUERY_CHARS
        ].strip()

        raw_limit = frame.get("limit", 4)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            limit = 4
        else:
            limit = max(1, min(_SELF_RECALL_MAX_LIMIT, raw_limit))

        memory_hub = getattr(self.service, "memory_hub", None)
        raw_items: list[Any] = []
        if memory_hub is not None and hasattr(memory_hub, "recall_self_memories"):
            try:
                recalled = await memory_hub.recall_self_memories(
                    domain_scope=verified_domain,
                    query=clean_query,
                    limit=limit,
                    now=self.clock(),
                )
                if isinstance(recalled, list):
                    raw_items = recalled
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "event=plugin_self_recall_failed plugin=%s err=%s",
                    session.plugin_id,
                    type(exc).__name__,
                )
                await self._send_frame(
                    session,
                    {
                        "type": "kernel.result",
                        "id": req_id,
                        "ok": False,
                        "error": "self_recall_failed",
                    },
                )
                return

        scrubbed = _scrub_json_secrets(raw_items[:limit], self._all_secrets())
        items = (
            [item for item in scrubbed if isinstance(item, dict)]
            if isinstance(scrubbed, list)
            else []
        )
        await self._send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {"items": items},
                "items": items,
            },
        )

    async def _handle_world_event(
        self,
        session: _PluginSession,
        frame: dict[str, Any],
        *,
        guard: Callable[[], bool] | None = None,
    ) -> None:
        if "sensors" not in session.scopes:
            raise Rejected("plugin_scope_rejected")
        raw_type = frame.get("event_type")
        if not isinstance(raw_type, str) or not _EVENT_TYPE_RE.fullmatch(raw_type):
            raise Rejected("plugin_invalid_schema")
        importance = frame.get("importance", "normal")
        if importance not in ("low", "normal", "high"):
            raise Rejected("plugin_invalid_schema")
        raw_payload = frame.get("payload", {})
        if not isinstance(raw_payload, dict) or len(raw_payload) > 32:
            raise Rejected("plugin_invalid_schema")
        raw_report = frame.get("report_text")
        if raw_report is not None and not isinstance(raw_report, str):
            raise Rejected("plugin_invalid_schema")
        raw_longnick = frame.get("mood_longnick")
        if raw_longnick is not None and not isinstance(raw_longnick, str):
            raise Rejected("plugin_invalid_schema")
        raw_chronicle_text = frame.get("chronicle_text")
        if raw_chronicle_text is not None and not isinstance(raw_chronicle_text, str):
            raise Rejected("plugin_invalid_schema")
        raw_chronicle_dedupe_key = frame.get("chronicle_dedupe_key")
        if raw_chronicle_dedupe_key is not None and not isinstance(raw_chronicle_dedupe_key, str):
            raise Rejected("plugin_invalid_schema")
        raw_participants = frame.get("participants")
        if raw_participants is not None and (
            not isinstance(raw_participants, list)
            or len(raw_participants) > _WORLD_EVENT_SELF_MAX_LIST_ITEMS
        ):
            raise Rejected("plugin_invalid_schema")
        raw_chat_highlights = frame.get("chat_highlights")
        if raw_chat_highlights is not None and (
            not isinstance(raw_chat_highlights, list)
            or len(raw_chat_highlights) > _WORLD_EVENT_SELF_MAX_LIST_ITEMS
        ):
            raise Rejected("plugin_invalid_schema")
        raw_public_summary = frame.get("public_summary")
        if raw_public_summary is not None and not isinstance(raw_public_summary, str):
            raise Rejected("plugin_invalid_schema")
        raw_tainted = frame.get("tainted_by_owner")
        if raw_tainted is not None and not isinstance(raw_tainted, bool):
            raise Rejected("plugin_invalid_schema")
        raw_lineage_id = frame.get("lineage_id")
        if raw_lineage_id is not None and not isinstance(raw_lineage_id, str):
            raise Rejected("plugin_invalid_schema")
        raw_self_category = frame.get("self_category")
        if raw_self_category is not None and not isinstance(raw_self_category, str):
            raise Rejected("plugin_invalid_schema")

        want_write_ledger, clean_key = self._parse_world_event_controls(frame, raw_payload)
        clean_payload = _sanitize_payload(raw_payload, self.s)
        clean_type = sanitize_sensor_text(raw_type, self.s, max_tokens=24)[:48]
        if not clean_type:
            raise Rejected("plugin_invalid_schema")

        hook = self._get_domain_hook(session.plugin_id)
        if guard is None and hook is not None and hook.world_event_guard is not None:
            guard = hook.world_event_guard(self, session, raw_payload)

        def may_publish() -> bool:
            return (guard is None or guard()) and self.allows_public_event(
                session.plugin_id, clean_type, raw_payload
            )

        public = may_publish()
        ws = getattr(self.service, "world_state", None)
        if public and ws is not None and hasattr(ws, "publish_event"):
            exp = getattr(ws, "experience", None)
            if exp is not None and not getattr(exp, "ready", True) and hasattr(ws, "initialize"):
                await ws.initialize()
                public = may_publish()
            if public:
                await ws.publish_event(
                    session.plugin_id,
                    clean_type,
                    clean_payload,
                    importance=importance,
                    business_key=clean_key,
                )

        want_owner_recap = frame.get("owner_recap") is True
        raw_summary = frame.get("summary")
        if not (isinstance(raw_summary, str) and raw_summary.strip()) and (
            want_write_ledger or want_owner_recap
        ):
            for fallback_key in ("summary", "patrol_summary", "topic"):
                candidate = clean_payload.get(fallback_key)
                if isinstance(candidate, str) and candidate.strip():
                    raw_summary = candidate
                    break
        if isinstance(raw_summary, str) and raw_summary.strip():
            # Two-bus boundary: world.event is a transient global_events pulse (plus optional
            # owner_recap/chronicle) by default. Persisting a stateful event_ledger TODO requires
            # explicit opt-in via write_ledger=True so completed recaps never linger as unconsumable
            # pending rows.
            # The source may have closed or changed audience while the
            # transient event was publishing. Do not create a new public TODO.
            if public and want_write_ledger and may_publish():
                await self._post_world_event_ledger(
                    session,
                    frame=frame,
                    raw_payload=raw_payload,
                    clean_payload=clean_payload,
                    clean_type=clean_type,
                    clean_key=clean_key,
                    importance=importance,
                    raw_summary=raw_summary,
                )
            if want_owner_recap and (guard is None or guard()):
                await self._record_world_event_owner_recap(
                    session,
                    frame=frame
                    if public and may_publish()
                    else {**frame, "tainted_by_owner": True},
                    raw_payload=raw_payload,
                    clean_type=clean_type,
                    clean_key=clean_key,
                    raw_summary=raw_summary,
                )

        if hook is not None and hook.on_world_event is not None and (guard is None or guard()):
            await hook.on_world_event(self, session, clean_type, raw_payload, frame)

        if isinstance(frame.get("id"), str) and frame["id"]:
            await self._send_frame(
                session, {"type": "world.event.ack", "id": frame["id"], "accepted": True}
            )

    async def _handle_ledger_consume(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        req_id = frame.get("id")
        if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
            raise Rejected("plugin_invalid_schema")
        if "sensors" not in session.scopes:
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "plugin_scope_rejected",
                },
            )
            raise Rejected("plugin_scope_rejected")
        raw_ref = frame.get("ref")
        if not isinstance(raw_ref, str) or not raw_ref.strip() or len(raw_ref) > 256:
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "invalid_ledger_ref",
                },
            )
            return
        clean_ref = sanitize_sensor_text(raw_ref.strip(), self.s, max_tokens=40)[:128].strip()
        if not clean_ref:
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "invalid_ledger_ref",
                },
            )
            return
        ledger = getattr(self.service, "event_ledger", None)
        consumed = False
        if ledger is not None and hasattr(ledger, "consume"):
            try:
                consumed = bool(
                    await ledger.consume(
                        clean_ref,
                        consumer=session.plugin_id,
                        allow_owner_private=False,
                        allowed_sources={session.plugin_id},
                        raise_transient_errors=True,
                        now=self.clock(),
                    )
                )
            except MemoryServiceError:
                # A definitive False settles an absent or already-consumed key.
                # A temporary transport failure must stay retryable by the plugin.
                await self._send_frame(
                    session,
                    {
                        "type": "kernel.result",
                        "id": req_id,
                        "ok": False,
                        "error": "ledger_unavailable",
                    },
                )
                return
        await self._send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {"consumed": consumed},
            },
        )

    async def _handle_chat_inbound(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        if "chat" not in session.scopes or session.proxy is None:
            raise Rejected("plugin_scope_rejected")
        platform = frame.get("platform")
        if (
            not isinstance(platform, str)
            or platform in RESERVED_CHAT_PLATFORMS
            or platform not in session.proxy.chat_platforms
        ):
            raise Rejected("plugin_scope_rejected")

        raw_images = frame.get("images") or []
        raw_files = frame.get("files") or []
        raw_audios = frame.get("audios") or []
        if (raw_images or raw_files or raw_audios) and "media" not in session.scopes:
            raise Rejected("plugin_scope_rejected")
        if (
            not isinstance(raw_images, list)
            or not isinstance(raw_files, list)
            or not isinstance(raw_audios, list)
        ):
            raise Rejected("plugin_invalid_schema")

        kind = frame.get("kind", "private")
        if kind not in ("private", "group"):
            raise Rejected("plugin_invalid_schema")
        raw_user_id = frame.get("user_id")
        if not isinstance(raw_user_id, str) or not raw_user_id.strip():
            raise Rejected("plugin_invalid_schema")
        user_id = raw_user_id.strip()
        conv_id = str(
            frame.get("conversation_id") or (user_id if kind == "private" else "")
        ).strip()
        if not conv_id or (kind == "private" and conv_id != user_id):
            raise Rejected("plugin_invalid_schema")
        bot_id = str(frame.get("bot_id") or session.plugin_id).strip()[:64]
        event_id = str(frame.get("event_id") or uuid.uuid4().hex).strip()[:256]
        text = clean_text(str(frame.get("text") or ""))[:24000]
        addressed = frame.get("addressed")
        if not isinstance(addressed, bool):
            addressed = kind == "private"
        raw_ts = frame.get("created_at", self.clock())
        created_at = (
            float(raw_ts)
            if isinstance(raw_ts, int | float)
            and not isinstance(raw_ts, bool)
            and math.isfinite(float(raw_ts))
            else self.clock()
        )
        sender_nickname = sanitize_sensor_text(
            str(frame.get("sender_nickname") or ""), self.s, max_tokens=20
        )[:80]
        group_name = sanitize_sensor_text(
            str(frame.get("group_name") or ""), self.s, max_tokens=24
        )[:100]
        raw_reply_ids = frame.get("reply_ids") or []
        if not isinstance(raw_reply_ids, list):
            raise Rejected("plugin_invalid_schema")
        reply_ids = [
            clean_text(str(item)).strip()[:128]
            for item in raw_reply_ids[:2]
            if isinstance(item, str | int) and clean_text(str(item)).strip()
        ]
        raw_cmd_text = frame.get("command_text")
        command_text: str | None = None
        if raw_cmd_text is not None:
            if not isinstance(raw_cmd_text, str):
                raise Rejected("plugin_invalid_schema")
            command_text = clean_text(raw_cmd_text)[:24000]
        forwarded = frame.get("forwarded") is True
        if forwarded:
            command_text = ""
        raw_attention = frame.get("attention_reason", "")
        if (
            not isinstance(raw_attention, str)
            or raw_attention not in _VALID_INBOUND_ATTENTION_REASONS
        ):
            raw_attention = ""

        if kind == "group" and not addressed and not raw_attention:
            direct_text = command_text if command_text is not None else text
            cls_reason, cls_addressed = classify_attention(
                "group", mentioned=False, text=direct_text
            )
            if direct_text.lstrip().startswith("/") and cls_reason != "command":
                cls_reason, cls_addressed = "", False
            if cls_reason in {"alias", "possible_alias", "command"}:
                addressed = cls_addressed
                raw_attention = cls_reason

        def _rewrite_media_item(item: Any, id_field: str) -> dict[str, Any]:
            if not isinstance(item, dict):
                raise Rejected("plugin_invalid_schema")
            cloned = dict(item)
            raw_id = cloned.get(id_field)
            if isinstance(raw_id, str) and raw_id.strip():
                tok = raw_id.strip()
                if not _PLUGIN_MEDIA_TOKEN_RE.fullmatch(tok) or tok in {".", ".."} or ".." in tok:
                    raise Rejected("plugin_invalid_schema")
                cloned[id_field] = f"{PLUGIN_MEDIA_PREFIX}{session.plugin_id}:{tok}"
                cloned["url"] = ""
            return cloned

        try:
            images = [
                ImageRef.model_validate(_rewrite_media_item(item, "file"))
                for item in raw_images[:2]
            ]
            files = [
                FileRef.model_validate(_rewrite_media_item(item, "file_id"))
                for item in raw_files[:2]
            ]
            audios = [
                AudioRef.model_validate(_rewrite_media_item(item, "file"))
                for item in raw_audios[:4]
            ]
            video_ids, short_urls = extract_bili_links(text, limit=5)
            msg = Message(
                platform=platform,
                bot_id=bot_id,
                event_id=event_id,
                user_id=user_id,
                kind=kind,
                conversation_id=conv_id,
                text=text,
                addressed=addressed,
                created_at=created_at,
                sender_nickname=sender_nickname,
                group_name=group_name,
                command_text=command_text,
                forwarded=forwarded,
                contains_forward=frame.get("contains_forward") is True,
                context_status=frame.get("context_status", []),
                reply_ids=reply_ids,
                attention_reason=raw_attention,  # type: ignore[arg-type]
                images=images,
                files=files,
                audios=audios,
                video_ids=video_ids,
                short_urls=short_urls,
            )
        except ValidationError:
            raise Rejected("plugin_invalid_schema") from None

        status = "ignored"
        # A switch can overtake a frame waiting in the domain queue. A disabled
        # bridge is a temporary condition, not a decision to discard the update.
        if not getattr(session.proxy, "enabled", True):
            status = "full"
        elif msg.created_at + self.s.event_ttl_seconds < self.clock():
            # Replayed updates past the queue deadline cannot start work. Validate
            # the frame above, but don't create a session or spend rate capacity.
            status = "ignored"
        elif hasattr(self.service, "accept_from"):
            if hasattr(session.proxy, "prepare_inbound"):
                msg = session.proxy.prepare_inbound(msg)
            try:
                status = await self.service.accept_from(session.proxy, msg)
            except Rejected as exc:
                if str(exc) != "session_capacity":
                    raise
                # Retrying a new session at the file cap would stall the shared
                # cursor for existing chats. Queue backpressure still returns full.
                status = "limited"
                if hasattr(self.service, "record"):
                    self.service.record("session_capacity")
            if status == "ignored" and not getattr(session.proxy, "enabled", True):
                status = "full"
        if isinstance(frame.get("id"), str) and frame["id"]:
            await self._send_frame(
                session,
                {"type": "chat.inbound.ack", "id": frame["id"], "status": status},
            )

    async def _handle_owner_notify(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        if "owner_notify" not in session.scopes:
            raise Rejected("plugin_scope_rejected")
        raw_text = frame.get("text")
        if not isinstance(raw_text, str):
            raise Rejected("plugin_invalid_schema")
        cleaned = sanitize_sensor_text(clean_text(raw_text), self.s, max_tokens=160)[:500].strip()
        if not cleaned:
            raise Rejected("plugin_invalid_schema")
        raw_code = frame.get("code") or "notify"
        safe_code = (
            raw_code if isinstance(raw_code, str) and _CODE_RE.fullmatch(raw_code) else "notify"
        )

        now = self.clock()
        history = self._notify_history.setdefault(session.plugin_id, deque())
        while history and (now - history[0]) > self.notify_cooldown:
            history.popleft()
        frame_id = frame.get("id") if isinstance(frame.get("id"), str) else None
        if len(history) >= self.notify_limit:
            if frame_id:
                await self._send_frame(
                    session,
                    {
                        "type": "owner.notify.ack",
                        "id": frame_id,
                        "ok": False,
                        "reason": "rate_limited",
                    },
                )
            return

        history.append(now)
        proactive = getattr(self.service, "proactive", None)
        delivered = False
        if proactive is not None:
            try:
                if hasattr(proactive, "alert"):
                    res = await proactive.alert(f"plugin:{session.plugin_id}:{safe_code}", cleaned)
                    delivered = res is not None
                elif hasattr(proactive, "enqueue"):
                    res = await proactive.enqueue("patrol", cleaned)
                    delivered = res is not None
            except Exception:
                delivered = False
        if frame_id:
            await self._send_frame(
                session,
                {
                    "type": "owner.notify.ack",
                    "id": frame_id,
                    "ok": True,
                    "queued": delivered,
                },
            )

    async def _handle_state_get(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        req_id = frame.get("id")
        if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
            raise Rejected("plugin_invalid_schema")
        state_key = frame.get("key")
        if not isinstance(state_key, str) or not _STATE_KEY_RE.fullmatch(state_key):
            await self._send_frame(
                session,
                {"type": "kernel.result", "id": req_id, "ok": False, "error": "invalid_state_key"},
            )
            return

        aad = f"{_VAULT_KV_PREFIX}{session.plugin_id}:{state_key}"
        async with self.store.lock:
            row = await self.store.one(
                "SELECT payload FROM plugin_kv_state WHERE plugin_id=? AND state_key=?",
                (session.plugin_id, state_key),
            )
        if row is not None:
            try:
                value = self.store.vault.open(aad, row[0])
                provider = self._get_state_fallback(session.plugin_id)
                if provider is not None and provider.filter_stored_state is not None:
                    value = provider.filter_stored_state(self, state_key, value)
            except Exception:
                await self._send_frame(
                    session,
                    {"type": "kernel.result", "id": req_id, "ok": False, "error": "state_corrupt"},
                )
                return
            # Seed session domain_state on reconnect reads too so source-liveness
            # guards do not fail open before the plugin issues its next state_set.
            if provider is not None and provider.on_state_set is not None:
                await provider.on_state_set(self, session, state_key, value)
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": True,
                    "result": {"found": True, "value": value},
                },
            )
            return

        provider = self._get_state_fallback(session.plugin_id)
        if provider is not None and provider.load_fallback is not None:
            outcome = await provider.load_fallback(self, session, state_key)
            if outcome is not None:
                if outcome.error is not None:
                    await self._send_frame(
                        session,
                        {
                            "type": "kernel.result",
                            "id": req_id,
                            "ok": False,
                            "error": outcome.error,
                        },
                    )
                    return
                await self._send_frame(
                    session,
                    {
                        "type": "kernel.result",
                        "id": req_id,
                        "ok": True,
                        "result": {"found": outcome.found, "value": outcome.value},
                    },
                )
                return

        if session.plugin_id == "weather" and state_key == "location":
            async with self.store.lock:
                legacy_row = await self.store.one(
                    "SELECT payload FROM admin_config WHERE key='weather_location'"
                )
            if legacy_row is not None:
                try:
                    saved = self.store.vault.open("admin:weather_location", legacy_row[0])
                except Exception:
                    saved = None
                if isinstance(saved, dict) and saved.get("place") is not None:
                    await self._send_frame(
                        session,
                        {
                            "type": "kernel.result",
                            "id": req_id,
                            "ok": True,
                            "result": {"found": True, "value": saved["place"]},
                        },
                    )
                    return

        await self._send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {"found": False, "value": None},
            },
        )

    async def _table_exists(self, table_name: str) -> bool:
        row = await self.store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        return row is not None

    async def _handle_state_set(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        req_id = frame.get("id")
        if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
            raise Rejected("plugin_invalid_schema")
        state_key = frame.get("key")
        if not isinstance(state_key, str) or not _STATE_KEY_RE.fullmatch(state_key):
            await self._send_frame(
                session,
                {"type": "kernel.result", "id": req_id, "ok": False, "error": "invalid_state_key"},
            )
            return
        if "value" not in frame:
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "invalid_state_value",
                },
            )
            return
        value = frame["value"]
        try:
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "invalid_state_value",
                },
            )
            return
        provider = self._get_state_fallback(session.plugin_id)
        kv_limit = _LEGACY_KV_VALUE_BYTES
        if provider is not None and provider.max_kv_value_bytes is not None:
            kv_limit = max(1, min(int(provider.max_kv_value_bytes), _MAX_KV_VALUE_BYTES))
        if len(encoded) > kv_limit:
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "state_value_too_large",
                },
            )
            return
        stored_value = value
        if provider is not None and provider.filter_stored_state is not None:
            stored_value = provider.filter_stored_state(
                self, state_key, json.loads(encoded.decode("utf-8"))
            )
        aad = f"{_VAULT_KV_PREFIX}{session.plugin_id}:{state_key}"
        blob = self.store.vault.seal(aad, stored_value)
        now = self.clock()
        key_limit_exceeded = False
        async with self.store.transaction():
            existing = await self.store.one(
                "SELECT 1 FROM plugin_kv_state WHERE plugin_id=? AND state_key=?",
                (session.plugin_id, state_key),
            )
            if existing is None:
                cnt_row = await self.store.one(
                    "SELECT COUNT(*) FROM plugin_kv_state WHERE plugin_id=?",
                    (session.plugin_id,),
                )
                if cnt_row is not None and int(cnt_row[0]) >= _MAX_KV_KEYS_PER_PLUGIN:
                    key_limit_exceeded = True
            if not key_limit_exceeded:
                await self.store.db.execute(
                    "INSERT INTO plugin_kv_state(plugin_id, state_key, payload, updated) "
                    "VALUES (?,?,?,?) "
                    "ON CONFLICT(plugin_id, state_key) DO UPDATE SET "
                    "payload=excluded.payload, updated=excluded.updated",
                    (session.plugin_id, state_key, blob, now),
                )
        if key_limit_exceeded:
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "state_key_limit_exceeded",
                },
            )
            return
        if provider is not None and provider.on_state_set is not None:
            await provider.on_state_set(self, session, state_key, stored_value)
        await self._send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": True, "result": {"saved": True}},
        )

    async def _handle_state_delete(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        req_id = frame.get("id")
        if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
            raise Rejected("plugin_invalid_schema")
        state_key = frame.get("key")
        if not isinstance(state_key, str) or not _STATE_KEY_RE.fullmatch(state_key):
            await self._send_frame(
                session,
                {"type": "kernel.result", "id": req_id, "ok": False, "error": "invalid_state_key"},
            )
            return
        provider = self._get_state_fallback(session.plugin_id)
        async with self.store.transaction():
            cur = await self.store.db.execute(
                "DELETE FROM plugin_kv_state WHERE plugin_id=? AND state_key=?",
                (session.plugin_id, state_key),
            )
            deleted = cur.rowcount > 0
            if provider is not None and provider.on_state_delete is not None:
                legacy_deleted = await provider.on_state_delete(self, session, state_key)
                deleted = deleted or bool(legacy_deleted)
            elif session.plugin_id == "weather" and state_key == "location":
                cur_legacy = await self.store.db.execute(
                    "DELETE FROM admin_config WHERE key='weather_location'"
                )
                deleted = deleted or (cur_legacy.rowcount > 0)
        await self._send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {"deleted": bool(deleted)},
            },
        )

    async def _handle_node_call(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        req_id = frame.get("id")
        if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
            raise Rejected("plugin_invalid_schema")
        if "node_bridge" not in session.scopes:
            log.warning(
                "event=plugin_node_bridge_rejected plugin=%s reason=scope_forbidden",
                session.plugin_id,
            )
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "scope_forbidden",
                },
            )
            return
        action = frame.get("action")
        params = frame.get("params", {})
        allowed_actions = _NODE_BRIDGE_PLUGIN_ACTIONS.get(session.plugin_id, frozenset())
        if not isinstance(action, str) or action not in allowed_actions:
            log.warning(
                "event=plugin_node_bridge_rejected plugin=%s action=%s",
                session.plugin_id,
                sanitize_sensor_text(str(action), self.s, max_tokens=16)[:64],
            )
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "node_action_forbidden",
                },
            )
            return
        if not isinstance(params, dict):
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "node_invalid_params",
                },
            )
            return
        if session.inflight_node_calls >= _MAX_NODE_BRIDGE_INFLIGHT:
            await self._send_frame(
                session,
                {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": False,
                    "error": "node_backpressure",
                },
            )
            return
        session.inflight_node_calls += 1

        async def _dispatch() -> None:
            try:
                nt = getattr(self.service, "node_transport", None)
                if nt is None:
                    await self._send_frame(
                        session,
                        {
                            "type": "kernel.result",
                            "id": req_id,
                            "ok": False,
                            "error": "node_disconnected",
                        },
                    )
                    return
                try:
                    call_kwargs: dict[str, Any] = {}
                    if action == "mc.dispatch_goal":
                        try:
                            sig = inspect.signature(nt.call)
                        except (TypeError, ValueError):
                            sig = None
                        if sig is not None and (
                            "timeout" in sig.parameters
                            or any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in sig.parameters.values()
                            )
                        ):
                            base_timeout = float(getattr(self.s, "node_ws_rpc_timeout", 15.0))
                            call_kwargs["timeout"] = max(
                                base_timeout, _MC_DISPATCH_GOAL_RPC_TIMEOUT
                            )
                    data = await nt.call(action, params, **call_kwargs)
                except asyncio.CancelledError:
                    raise
                except Rejected as exc:
                    raw_err = str(exc).strip()
                    code = raw_err if _CODE_RE.fullmatch(raw_err) else "node_rpc_failed"
                    err_frame: dict[str, Any] = {
                        "type": "kernel.result",
                        "id": req_id,
                        "ok": False,
                        "error": code,
                    }
                    detail = getattr(exc, "detail", "")
                    if isinstance(detail, str) and detail and _CODE_RE.fullmatch(detail):
                        err_frame["message"] = detail
                    await self._send_frame(session, err_frame)
                    return
                except Exception:
                    await self._send_frame(
                        session,
                        {
                            "type": "kernel.result",
                            "id": req_id,
                            "ok": False,
                            "error": "node_rpc_failed",
                        },
                    )
                    return
                raw_obj = data if isinstance(data, dict) else {"data": data}
                hook = self._get_domain_hook(session.plugin_id)
                if hook is not None and hook.node_response_sanitizer is not None:
                    sanitized = hook.node_response_sanitizer(self, session, action, raw_obj)
                else:
                    sanitized = _sanitize_payload(raw_obj, self.s)
                res_frame: dict[str, Any] = {
                    "type": "kernel.result",
                    "id": req_id,
                    "ok": True,
                    "result": sanitized,
                }
                try:
                    encoded = json.dumps(res_frame, ensure_ascii=False, allow_nan=False).encode(
                        "utf-8"
                    )
                except (TypeError, ValueError):
                    await self._send_frame(
                        session,
                        {
                            "type": "kernel.result",
                            "id": req_id,
                            "ok": False,
                            "error": "node_invalid_response",
                        },
                    )
                    return
                if len(encoded) > self._max_frame_bytes():
                    await self._send_frame(
                        session,
                        {
                            "type": "kernel.result",
                            "id": req_id,
                            "ok": False,
                            "error": "node_frame_too_large",
                        },
                    )
                    return
                await self._send_frame(session, res_frame)
            finally:
                session.inflight_node_calls = max(0, session.inflight_node_calls - 1)

        if session.closed or session.fiber.state != "active":
            session.inflight_node_calls = max(0, session.inflight_node_calls - 1)
            return
        try:
            session.ctx.spawn(
                _dispatch(), name=f"plugin-node-call:{session.plugin_id}:{req_id[:16]}"
            )
        except RuntimeError:
            session.inflight_node_calls = max(0, session.inflight_node_calls - 1)

    async def relay_node_event(self, frame: dict[str, Any]) -> None:
        if not isinstance(frame, dict):
            return
        sanitized_frame = _sanitize_payload(frame, self.s)
        payload = {"type": "node.event", "frame": sanitized_frame}
        targets = [
            session
            for session in list(self._sessions.values())
            if session.ready and not session.closed and "node_bridge" in session.scopes
        ]
        if targets:
            await asyncio.gather(
                *(self._send_frame(session, payload) for session in targets),
                return_exceptions=True,
            )

    async def relay_node_state(self, connected: bool) -> None:
        payload = {"type": "node.state", "connected": bool(connected)}
        targets = [
            session
            for session in list(self._sessions.values())
            if session.ready and not session.closed and "node_bridge" in session.scopes
        ]
        if targets:
            await asyncio.gather(
                *(self._send_frame(session, payload) for session in targets),
                return_exceptions=True,
            )

    async def broadcast_world_event(self, event: Any) -> None:
        if isinstance(event, dict):
            payload = event.get("payload")
            event_type = event.get("event_type")
            event_id = event.get("id") or ""
            created_at = event.get("created_at", self.clock())
            source_module = event.get("source_module") or ""
            importance = event.get("importance") or "normal"
        else:
            payload = getattr(event, "payload", None)
            event_type = getattr(event, "event_type", None)
            event_id = getattr(event, "id", "") or ""
            created_at = getattr(event, "created_at", self.clock())
            source_module = getattr(event, "source_module", "") or ""
            importance = getattr(event, "importance", "normal") or "normal"

        if not isinstance(payload, dict):
            return
        if payload.get("private_first") or payload.get("owner_private"):
            return
        if not isinstance(event_type, str) or not _EVENT_TYPE_RE.fullmatch(event_type):
            return
        clean_ts = (
            float(created_at)
            if isinstance(created_at, int | float)
            and not isinstance(created_at, bool)
            and math.isfinite(float(created_at))
            else self.clock()
        )
        sanitized_dict = {
            "id": sanitize_sensor_text(str(event_id), self.s, max_tokens=24)[:64],
            "created_at": clean_ts,
            "source_module": sanitize_sensor_text(str(source_module), self.s, max_tokens=24)[:64],
            "event_type": sanitize_sensor_text(event_type, self.s, max_tokens=24)[:48],
            "importance": importance if importance in ("low", "normal", "high") else "normal",
            "payload": _sanitize_payload(payload, self.s),
        }
        frame = {"type": "world.event.broadcast", "event": sanitized_dict}
        targets = [
            session
            for session in list(self._sessions.values())
            if session.ready and not session.closed and event_type in session.event_subscriptions
        ]
        if targets:
            await asyncio.gather(
                *(self._send_frame(session, frame) for session in targets),
                return_exceptions=True,
            )

    def _wake_chat_queue(self) -> None:
        signal_queue_wakeup(self.store, "job_wakeup")
        signal_queue_wakeup(self.store, "reply_wakeup")

    async def _handle_plugin_status(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        proxy = session.proxy
        if proxy is None:
            return
        if "status" in frame and frame["status"] is not None:
            raw_status = frame["status"]
            if not isinstance(raw_status, dict):
                raise Rejected("plugin_invalid_schema")
            offline = [p for p in proxy.chat_platforms if not proxy.chat_connected(p)]
            proxy.apply_remote_status(raw_status)
            resumed = [p for p in offline if proxy.chat_connected(p)]
            if resumed:
                self._wake_chat_queue()
                proactive = getattr(self.service, "proactive", None)
                if getattr(proactive, "platform", None) in resumed:
                    signal_queue_wakeup(proactive, "wakeup")
        if "configuration_issue" in frame:
            raw_issue = frame["configuration_issue"]
            if raw_issue is None or raw_issue == "":
                proxy._configuration_issue = None
            elif isinstance(raw_issue, str) and _CODE_RE.fullmatch(raw_issue):
                proxy._configuration_issue = raw_issue
            else:
                raise Rejected("plugin_invalid_schema")
        if "unavailable_actions" in frame and frame["unavailable_actions"] is not None:
            raw_unavail = frame["unavailable_actions"]
            if (
                not isinstance(raw_unavail, dict)
                or len(raw_unavail) > _MAX_UNAVAILABLE_ACTIONS_PER_STATUS
            ):
                raise Rejected("plugin_invalid_schema")
            declared = {a.name for a in proxy.actions()}
            if not raw_unavail:
                proxy._action_unavailable.clear()
            else:
                for act_name, reason in raw_unavail.items():
                    if not isinstance(act_name, str) or not _ACTION_NAME_RE.fullmatch(act_name):
                        raise Rejected("plugin_invalid_schema")
                    if act_name not in declared:
                        raise Rejected("plugin_scope_rejected")
                    if reason is None or reason == "":
                        proxy._action_unavailable.pop(act_name, None)
                    elif isinstance(reason, str) and _CODE_RE.fullmatch(reason):
                        proxy._action_unavailable[act_name] = reason
                    else:
                        raise Rejected("plugin_invalid_schema")
        if "current_activity" in frame:
            raw_act = frame["current_activity"]
            if raw_act is None or raw_act == "":
                proxy._current_activity = None
            elif isinstance(raw_act, str) and _CODE_RE.fullmatch(raw_act):
                proxy._current_activity = raw_act
            else:
                raise Rejected("plugin_invalid_schema")
        if isinstance(frame.get("id"), str) and frame["id"]:
            await self._send_frame(
                session,
                {"type": "plugin.status.ack", "id": frame["id"], "ok": True},
            )

    async def _handle_world_activity(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        if "sensors" not in session.scopes:
            raise Rejected("plugin_scope_rejected")
        raw_task = frame.get("active_task", "")
        if raw_task is None:
            raw_task = ""
        if not isinstance(raw_task, str):
            raise Rejected("plugin_invalid_schema")
        active_task = sanitize_sensor_text(raw_task, self.s, max_tokens=16)[:32]
        disconnected = frame.get("disconnected", False)
        if not isinstance(disconnected, bool):
            raise Rejected("plugin_invalid_schema")
        raw_ts = frame.get("updated_at")
        if raw_ts is None:
            updated_at = self.clock()
        elif (
            isinstance(raw_ts, int | float)
            and not isinstance(raw_ts, bool)
            and math.isfinite(float(raw_ts))
            and float(raw_ts) >= 0.0
        ):
            updated_at = float(raw_ts)
        else:
            raise Rejected("plugin_invalid_schema")

        kind = frame.get("kind")
        activity_entry = (
            self._resolve_activity_handler(kind) if isinstance(kind, str) and kind else None
        )
        if activity_entry is not None:
            owner_id, activity_handler = activity_entry
            if session.plugin_id != owner_id:
                raise Rejected("plugin_scope_rejected")
            await activity_handler(self, session, frame, updated_at)
        else:
            if kind is not None and (not isinstance(kind, str) or not _CODE_RE.fullmatch(kind)):
                raise Rejected("plugin_invalid_schema")
            ws = getattr(self.service, "world_state", None)
            if (
                ws is not None
                and hasattr(ws, "experience")
                and (
                    session.plugin_id == "minecraft"
                    or (session.proxy is not None and session.proxy.attention_level == "HIGH")
                )
            ):
                exp = ws.experience
                if not getattr(exp, "ready", True) and hasattr(ws, "initialize"):
                    await ws.initialize()
                await exp.mc_snapshot(active_task, updated_at, disconnected=disconnected)
        if isinstance(frame.get("id"), str) and frame["id"]:
            await self._send_frame(
                session,
                {"type": "world.activity.ack", "id": frame["id"], "accepted": True},
            )

    async def _handle_world_reaction(self, session: _PluginSession, frame: dict[str, Any]) -> None:
        if "actions" not in session.scopes or "sensors" not in session.scopes:
            raise Rejected("plugin_scope_rejected")
        frame_id = frame.get("id") if isinstance(frame.get("id"), str) else None

        async def _reject(reason: str) -> None:
            log.warning(
                "event=plugin_reaction_rejected plugin=%s reason=%s",
                session.plugin_id,
                reason,
            )
            if frame_id:
                await self._send_frame(
                    session,
                    {
                        "type": "world.reaction.ack",
                        "id": frame_id,
                        "ok": False,
                        "reason": reason,
                    },
                )

        action_name = frame.get("action_name")
        registry = getattr(self.service, "modules", None)
        if (
            not isinstance(action_name, str)
            or not _ACTION_NAME_RE.fullmatch(action_name)
            or registry is None
            or registry.catalog.owners.get(action_name) != session.plugin_id
        ):
            await _reject("action_not_owned")
            return
        spec = registry.catalog.actions.get(action_name)
        if spec is None:
            await _reject("unknown_action")
            return

        raw_note = frame.get("note") if "note" in frame else frame.get("intent_note", "")
        if not isinstance(raw_note, str):
            await _reject("invalid_note")
            return
        clean_note = sanitize_sensor_text(clean_text(raw_note), self.s, max_tokens=64)[:240].strip()
        if not clean_note:
            await _reject("empty_note")
            return

        raw_args = frame.get("arguments")
        if raw_args is None:
            raw_args = {}
        if not isinstance(raw_args, dict):
            await _reject("invalid_action_arguments")
            return
        clean_args = _sanitize_payload(raw_args, self.s)

        raw_ttl = frame.get("ttl", 7200)
        if (
            isinstance(raw_ttl, bool)
            or not isinstance(raw_ttl, int | float)
            or not math.isfinite(float(raw_ttl))
            or float(raw_ttl) <= 0
            or float(raw_ttl) > 86400
        ):
            await _reject("invalid_ttl")
            return
        ttl = float(raw_ttl)

        raw_delay = frame.get("delay", 0)
        if (
            isinstance(raw_delay, bool)
            or not isinstance(raw_delay, int | float)
            or not math.isfinite(float(raw_delay))
            or float(raw_delay) < 0
            or float(raw_delay) > 3600
        ):
            await _reject("invalid_delay")
            return
        delay = float(raw_delay)

        raw_ev_id = frame.get("source_event_id") or ""
        if not isinstance(raw_ev_id, str):
            await _reject("invalid_source_event_id")
            return
        source_event_id = sanitize_sensor_text(raw_ev_id, self.s, max_tokens=16)[:64]

        raw_legacy_mod = frame.get("legacy_module") or ""
        if not isinstance(raw_legacy_mod, str) or (
            raw_legacy_mod and raw_legacy_mod != session.plugin_id
        ):
            await _reject("invalid_legacy_module")
            return

        raw_legacy_verb = frame.get("legacy_verb") or ""
        if not isinstance(raw_legacy_verb, str):
            await _reject("invalid_legacy_verb")
            return
        legacy_verb = sanitize_sensor_text(raw_legacy_verb, self.s, max_tokens=16)[:64]

        raw_scope = frame.get("target_scope") or ""
        if not isinstance(raw_scope, str):
            await _reject("invalid_action_audience")
            return
        target_scope = sanitize_sensor_text(raw_scope, self.s, max_tokens=24)[:128]

        ws = getattr(self.service, "world_state", None)
        if ws is None or not hasattr(ws, "enqueue_intent"):
            await _reject("world_state_unavailable")
            return
        exp = getattr(ws, "experience", None)
        if exp is not None and not getattr(exp, "ready", True) and hasattr(ws, "initialize"):
            await ws.initialize()

        now = self.clock()
        dedupe_key = (
            f"plugin_rule:{session.plugin_id}:{action_name}:{source_event_id}"[:160]
            if source_event_id
            else None
        )
        mood = str(getattr(getattr(ws, "current", None), "mood", "") or "calm")
        try:
            ticket = IntentTicketCreate(
                action_name=action_name,
                target_scope=target_scope,
                origin="rule",
                target_module=session.plugin_id,
                action_type=legacy_verb or action_name,
                source_event_id=source_event_id,
                source_module=session.plugin_id,
                arguments=clean_args,
                execute_after=now + delay,
                expire_at=now + delay + ttl,
                gate_condition={"milestone_event_id": source_event_id} if source_event_id else {},
                intent_note=clean_note,
                mood=mood,
                dedupe_key=dedupe_key,
            )
            engine = getattr(self.service, "life_engine", None)
            if engine is not None and hasattr(engine, "resolve"):
                engine.resolve(ticket.model_dump())
            else:
                if reason := registry.inactive_reason(session.plugin_id):
                    raise ValueError(reason)
                if "rule" not in spec.origins:
                    raise ValueError("action_origin_forbidden")
                if spec.social != bool(target_scope):
                    raise ValueError("invalid_action_audience")
                spec.arguments.model_validate(clean_args)
        except ValueError as exc:
            await _reject(reject_reason(exc))
            return

        intent_id = await ws.enqueue_intent(ticket, now=now)
        engine = getattr(self.service, "life_engine", None)
        if engine is not None and getattr(engine, "wakeup", None) is not None:
            engine.wakeup.set()
        log.info(
            "event=plugin_reaction_enqueued plugin=%s action=%s",
            session.plugin_id,
            action_name,
        )
        if frame_id:
            await self._send_frame(
                session,
                {
                    "type": "world.reaction.ack",
                    "id": frame_id,
                    "ok": True,
                    "intent_id": intent_id,
                },
            )
