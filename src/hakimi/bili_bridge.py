"""Kernel bridge proxies for external `bilibili_surf` hot-plug plugin."""

from __future__ import annotations

import time as time
from typing import Any

from hakimi_plugin_sdk.bili_common import (
    BVID,
    BVID_RE,
    COVER_URL_RE,
    CREDENTIAL_KEYS,
    MAX_COVER_THUMB_BYTES,
    MID_RE,
    RISK_COOLDOWN_SECONDS,
)
from hakimi_plugin_sdk.bili_common import (
    PUBLIC_DEGRADE_ERRORS as PUBLIC_DEGRADE_ERRORS,
)
from hakimi_plugin_sdk.bili_common import (
    RANKING_ALLOWED_RIDS as RANKING_ALLOWED_RIDS,
)
from hakimi_plugin_sdk.bili_common import (
    RISK_CODES as RISK_CODES,
)
from hakimi_plugin_sdk.bili_common import (
    BiliPolicy as BiliPolicy,
)
from hakimi_plugin_sdk.bili_common import (
    validate_cookie as validate_cookie,
)

from .bili_automation import handle_exchange
from .bili_bridge_client import RemoteBiliClient
from .bili_bridge_common import (
    _BILI_PRIVATE_HANDLE_MAX_COMMITS,
    _BILI_PRIVATE_HANDLE_TTL_SECONDS,
    _BILI_PRIVATE_SHARE_PRIORITY_SECONDS,
    _MAX_BILI_PRIVATE_HANDLES,
    BILI_BROWSE_KINDS,
    BILI_SEARCH_TYPES,
)
from .bili_bridge_common import (
    _MAX_OWNER_DM_SEEN as _MAX_OWNER_DM_SEEN,
)
from .bili_bridge_common import (
    _OWNER_DM_SEEN_TTL_SECONDS as _OWNER_DM_SEEN_TTL_SECONDS,
)
from .bili_bridge_common import (
    _PUBLIC_DEGRADE_ERRORS as _PUBLIC_DEGRADE_ERRORS,
)
from .bili_bridge_common import (
    _REVOCATION_ERRORS as _REVOCATION_ERRORS,
)
from .bili_bridge_common import (
    _RISK_CODES as _RISK_CODES,
)
from .bili_bridge_common import (
    _RPC_TRANSPORT_ERRORS as _RPC_TRANSPORT_ERRORS,
)
from .bili_bridge_common import (
    _clean_policy_dict as _clean_policy_dict,
)
from .bili_bridge_common import (
    _coin_balance_from_account as _coin_balance_from_account,
)
from .bili_bridge_common import (
    _env_policy_dict as _env_policy_dict,
)
from .bili_bridge_common import (
    _extract_frame_body as _extract_frame_body,
)
from .bili_bridge_common import (
    _finite_float as _finite_float,
)
from .bili_bridge_common import (
    _is_active_follow as _is_active_follow,
)
from .bili_bridge_common import (
    _normalize_follow_items as _normalize_follow_items,
)
from .bili_bridge_common import (
    _private_priority_visible as _private_priority_visible,
)
from .bili_bridge_common import (
    _secret_str as _secret_str,
)
from .bili_bridge_common import (
    _to_video as _to_video,
)
from .bili_bridge_common import (
    _validate_cookie_str as _validate_cookie_str,
)
from .bili_bridge_common import (
    log as log,
)
from .bili_bridge_frames import (
    _handle_bili_draft_create,
    _handle_bili_owner_dm_video,
)
from .bili_bridge_frames import (
    _load_bus_bili_policy as _load_bus_bili_policy,
)
from .bili_bridge_frames import (
    _process_owner_dm_video as _process_owner_dm_video,
)
from .bili_bridge_frames import (
    _send_owner_bili_dm_reply as _send_owner_bili_dm_reply,
)
from .bili_bridge_private_topics import (
    _bili_on_session_close,
    _bili_on_world_activity,
    _bili_on_world_event,
    _bili_sanitize_node_response,
    _handle_bili_memory_preferences,
    _handle_bili_private_topic_commit,
)
from .bili_bridge_private_topics import (
    _bili_private_handles as _bili_private_handles,
)
from .bili_bridge_private_topics import (
    _next_bili_private_topic as _next_bili_private_topic,
)
from .bili_bridge_state import (
    _bili_on_state_delete,
    _bili_on_state_set,
    _load_bili_state_fallback,
)
from .bili_bridge_watcher_admin import RemoteBiliWatcherAdminMixin
from .bili_bridge_watcher_core import RemoteBiliWatcherCoreMixin
from .bili_bridge_watcher_history import RemoteBiliWatcherHistoryMixin
from .bot_server import is_persona_owner as is_persona_owner
from .budget_policy import PATROL_LANE
from .output_links import filter_reply_links as filter_reply_links
from .plugin_bus import (
    _MAX_KV_VALUE_BYTES,
    DomainFrameSpec,
    DomainHook,
    StateFallbackProvider,
    register_default_domain_hook,
)
from .plugin_bus import (
    RemoteModuleProxy as RemoteModuleProxy,
)
from .plugin_bus import (
    StateFallbackOutcome as StateFallbackOutcome,
)
from .plugin_bus import (
    _sanitize_payload as _sanitize_payload,
)
from .plugin_bus import (
    _scrub_json_secrets as _scrub_json_secrets,
)
from .plugin_bus import (
    ensure_plugin_kv_state_table as ensure_plugin_kv_state_table,
)
from .roaming_logger import redact_public_summary as redact_public_summary
from .security import (
    Rejected as Rejected,
)
from .security import (
    clean_text as clean_text,
)
from .security import (
    configured_secrets as configured_secrets,
)
from .security import (
    safe_output as safe_output,
)
from .security import (
    set_runtime_secret_bucket as set_runtime_secret_bucket,
)
from .social import (
    owner_target as owner_target,
)
from .social import (
    permits_chat_export as permits_chat_export,
)
from .sqlite_ddl import exec_ddl_statements
from .work_usage import model_work as model_work
from .world_state import private_event_audience as private_event_audience

BILI_PRIVATE_TOPICS_SCHEMA = """
CREATE TABLE IF NOT EXISTS bili_served_private_topics (
  receipt TEXT PRIMARY KEY
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bili_private_share_priority (
  bvid TEXT PRIMARY KEY,
  session_scope TEXT NOT NULL,
  expires_at REAL NOT NULL
);
"""


async def ensure_bili_private_tables(db: Any) -> None:
    """Ensure the canonical Bilibili private-topic tables exist inside the caller's transaction."""
    await exec_ddl_statements(db, BILI_PRIVATE_TOPICS_SCHEMA)


class RemoteBiliWatcher(
    RemoteBiliWatcherAdminMixin,
    RemoteBiliWatcherHistoryMixin,
    RemoteBiliWatcherCoreMixin,
):
    """Kernel-side proxy for Bilibili small-account patrol, KV credentials, and admin RPCs."""


BiliBridge = RemoteBiliWatcher


def build_bili_domain_hook() -> DomainHook:
    """Build the `DomainHook` + `StateFallbackProvider` bundle for `bilibili_surf`."""
    return DomainHook(
        plugin_id="bilibili_surf",
        frame_handlers=(
            DomainFrameSpec(
                frame_type="bili.patrol_exchange",
                handler=handle_exchange,
                owner_plugin_id="bilibili_surf",
                reply_on_backpressure=True,
            ),
            DomainFrameSpec(
                frame_type="bili.memory_preferences",
                handler=_handle_bili_memory_preferences,
                owner_plugin_id="bilibili_surf",
                reply_on_backpressure=True,
            ),
            DomainFrameSpec(
                frame_type="bili.private_topic_commit",
                handler=_handle_bili_private_topic_commit,
                owner_plugin_id="bilibili_surf",
                reply_on_backpressure=True,
            ),
            DomainFrameSpec(
                frame_type="bili.draft_create",
                handler=_handle_bili_draft_create,
                owner_plugin_id="bilibili_surf",
                reply_on_backpressure=True,
            ),
            DomainFrameSpec(
                frame_type="bili.owner_dm_video",
                handler=_handle_bili_owner_dm_video,
                owner_plugin_id="bilibili_surf",
                reply_on_backpressure=True,
            ),
        ),
        state_fallback=StateFallbackProvider(
            plugin_id="bilibili_surf",
            load_fallback=_load_bili_state_fallback,
            on_state_set=_bili_on_state_set,
            on_state_delete=_bili_on_state_delete,
            max_kv_value_bytes=_MAX_KV_VALUE_BYTES,
        ),
        on_world_event=_bili_on_world_event,
        activity_handlers={"bili_reading": _bili_on_world_activity},
        allowed_budget_lanes=frozenset({PATROL_LANE}),
        node_response_sanitizer=_bili_sanitize_node_response,
        on_session_close=_bili_on_session_close,
    )


def register_bili_plugin_bus_hooks(bus: Any | None = None) -> DomainHook:
    """Register Bilibili `PluginBus` hooks globally (when `bus is None`) or on `bus`."""
    hook = build_bili_domain_hook()
    if bus is None:
        register_default_domain_hook(hook)
    else:
        bus.register_domain_hook(hook)
    return hook


__all__ = [
    "BILI_BROWSE_KINDS",
    "BILI_PRIVATE_TOPICS_SCHEMA",
    "BILI_SEARCH_TYPES",
    "BVID",
    "BVID_RE",
    "COVER_URL_RE",
    "CREDENTIAL_KEYS",
    "MAX_COVER_THUMB_BYTES",
    "MID_RE",
    "RISK_COOLDOWN_SECONDS",
    "BiliBridge",
    "RemoteBiliClient",
    "RemoteBiliWatcher",
    "_BILI_PRIVATE_HANDLE_MAX_COMMITS",
    "_BILI_PRIVATE_HANDLE_TTL_SECONDS",
    "_BILI_PRIVATE_SHARE_PRIORITY_SECONDS",
    "_MAX_BILI_PRIVATE_HANDLES",
    "build_bili_domain_hook",
    "ensure_bili_private_tables",
    "register_bili_plugin_bus_hooks",
]


register_bili_plugin_bus_hooks()
