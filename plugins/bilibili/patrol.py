"""Standalone Bilibili account patrol engine backed by HakimiPluginClient KV & AI RPCs."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import random
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import ValidationError

from hakimi_plugin_sdk import PluginRpcError
from hakimi_plugin_sdk.bili_auth import (
    COOKIE_CONFIRM_PATH,
    COOKIE_INFO_PATH,
    COOKIE_REFRESH_CHECK_INTERVAL,
    COOKIE_REFRESH_PATH,
    CORRESPOND_PREFIX,
    PASSPORT_HEADERS,
    PASSPORT_ORIGIN,
    QR_GENERATE_PATH,
    QR_KEY_RE,
    QR_POLL_PATH,
    QR_SESSION_TTL_SECONDS,
    WEB_ORIGIN,
    correspond_path,
    encode_qr_matrix,
    extract_bili_set_cookies,
    extract_bili_url_cookies,
    extract_refresh_csrf,
    is_valid_token_value,
    validate_qr_url,
)
from hakimi_plugin_sdk.bili_common import (
    API_ORIGIN,
    BVID,
    COOKIE_NAMES,
    COVER_URL_RE,
    CREDENTIAL_KEYS,
    GET_PATHS,
    LIVE_AUTH_GET_PATHS,
    MAX_COVER_THUMB_BYTES,
    MID_RE,
    POST_PATHS,
    PRIVATE_SHARE_PRIORITY_SECONDS,
    PUBLIC_DEGRADE_ERRORS,
    PUBLIC_READ_PATHS,
    RANKING_ALLOWED_RIDS,
    RISK_CODES,
    RISK_COOLDOWN_SECONDS,
    SPI_PATH,
    SUBTITLE_HOSTS,
    USER_AGENT,
    VC_API_ORIGIN,
    VC_GET_PATHS,
    VC_POST_PATHS,
    BiliPolicy,
    CredentialUpdate,
    Pick,
    Selection,
    has_voucher,
    subtitle_text,
    subtitle_timestamp,
    validate_cookie,
    video_duration,
)
from hakimi_plugin_sdk.bili_common import (
    validate_subtitle_url as _common_validate_subtitle_url,
)
from hakimi_plugin_sdk.bili_http import (
    ACCOUNT_UNAVAILABLE_ERRORS,
    CDN_DECOUPLED_RISK_HTTP_STATUSES,
    MSGFEED_AT_PATH,
    MSGFEED_LIKE_PATH,
    MSGFEED_REPLY_PATH,
    PLUGIN_ACCOUNT_POLICY,
    RELATION_MODIFY_PATH,
    SILENT_PATROL_FAILURE_REASONS,
    VC_FETCH_MSGS_PATH,
    BiliAccountProtocolMixin,
    build_account_status,
    build_watched_event_payload,
    format_surfed_entry,
    format_watched_lookup,
    mask_account_mid,
    merge_credentials,
    normalize_cover_url,
    parse_inbox_notifications,
    parse_owner_dm_messages,
    parse_patrol_selection,
    public_patrol_candidate,
    strip_legacy_policy_fields,
)
from hakimi_plugin_sdk.bili_wbi import (
    MIXIN_KEY_ENC_TAB,
    bind_wbi_helpers,
)

from .client import (
    BiliClientError,
    BiliPublicClient,
    bounded_json,
    clean_text,
)

log = logging.getLogger("hakimi_plugin_bilibili")

MIXIN = MIXIN_KEY_ENC_TAB
MAX_READ_ATTEMPTS = 3
READ_RETRY_SECONDS = 3600
MAX_WATCHED_INDEX_ENTRIES = 200
MAX_RECENT_RUNS = 20
MAX_ACTIONS_LOG = 100

_MARKDOWN_SAFE = str.maketrans({"<": "＜", ">": "＞", "[": "［", "]": "］", "`": "｀", "!": "！"})
_PUBLIC_DEGRADE_ERRORS = PUBLIC_DEGRADE_ERRORS
# HTTP 403/567 edge/CDN errors are intentionally excluded from 12h risk cooldown
# (see test_cdn_errors_decoupled_from_12h_cooldown); HTTP 401 on authenticated API
# calls maps to `bili_cookie_expired` alongside JSON code -101.
_RISK_HTTP_STATUSES = CDN_DECOUPLED_RISK_HTTP_STATUSES
_normalize_cover_url = normalize_cover_url
wbi_keys, wbi_sign = bind_wbi_helpers(BiliClientError)


def _validate_subtitle_url(url: str) -> None:
    _common_validate_subtitle_url(url, error_cls=BiliClientError)


_validate_subtitle_url.__wrapped__ = _common_validate_subtitle_url  # type: ignore[attr-defined]


__all__ = [
    "API_ORIGIN",
    "BVID",
    "COOKIE_NAMES",
    "COVER_URL_RE",
    "CREDENTIAL_KEYS",
    "GET_PATHS",
    "LIVE_AUTH_GET_PATHS",
    "MAX_ACTIONS_LOG",
    "MAX_COVER_THUMB_BYTES",
    "MAX_READ_ATTEMPTS",
    "MAX_RECENT_RUNS",
    "MAX_WATCHED_INDEX_ENTRIES",
    "MIXIN",
    "POST_PATHS",
    "PRIVATE_SHARE_PRIORITY_SECONDS",
    "PUBLIC_DEGRADE_ERRORS",
    "PUBLIC_READ_PATHS",
    "RANKING_ALLOWED_RIDS",
    "READ_RETRY_SECONDS",
    "RISK_CODES",
    "RISK_COOLDOWN_SECONDS",
    "SPI_PATH",
    "SUBTITLE_HOSTS",
    "USER_AGENT",
    "VC_API_ORIGIN",
    "VC_GET_PATHS",
    "VC_POST_PATHS",
    "BiliPatrolEngine",
    "BiliPolicy",
    "CredentialUpdate",
    "Pick",
    "Selection",
    "has_voucher",
    "learning_source_label",
    "subtitle_text",
    "subtitle_timestamp",
    "validate_cookie",
    "video_duration",
    "wbi_keys",
    "wbi_sign",
]


def _truncate_text(text: str, limit: int) -> str:
    cleaned = clean_text(text)
    if len(cleaned) <= limit:
        return cleaned
    excerpt = cleaned[: max(0, limit - 1)]
    boundary = max(excerpt.rfind(mark) for mark in ("\n", "。", "！", "？", "!", "?"))
    if boundary >= 0:
        excerpt = excerpt[: boundary + 1]
    return excerpt.rstrip() + "…"


def _sanitize_summary(text: str, secrets: list[str], *, limit: int = 1000) -> str:
    cleaned = clean_text(text)
    if not cleaned or any(s and len(s) >= 8 and s in cleaned for s in secrets):
        raise BiliClientError("invalid_output")
    cleaned = (
        cleaned.replace("[CQ:", "［CQ:")
        .replace("@everyone", "＠everyone")
        .replace("@all", "＠all")
        .replace("@全体成员", "＠全体成员")
    )
    cleaned = _truncate_text(cleaned, limit)
    cleaned = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[联系方式已隐去]", cleaned)
    cleaned = re.sub(r"(?<!\w)\d{5,}(?!\w)", "[号码已隐去]", cleaned)
    cleaned = re.sub(r"@[\w\u4e00-\u9fff-]+", "[称呼已隐去]", cleaned)
    cleaned = re.sub(r"https?://\S+", "[链接省略]", cleaned)
    return cleaned.translate(_MARKDOWN_SAFE)[:3000]


def _resolve_timezone(tz_raw: Any) -> tuple[str, ZoneInfo]:
    candidate = str(tz_raw or "").strip() or "Asia/Shanghai"
    try:
        return candidate, ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return "Asia/Shanghai", ZoneInfo("Asia/Shanghai")


def learning_source_label(mode: str, material_scope: str) -> str:
    """Return an accurate Chinese source label for a learned Bilibili video."""
    if mode in {"video", "nas_video"}:
        return "公开原片学习"
    if mode == "nas_audio_keyframes":
        return "公开音画学习"
    if mode == "whisper_keyframes":
        return "公开长片转写学习"
    if mode == "whisper_queued":
        return "公开长片转写排队"
    if mode == "cn_storyboard":
        return "公开关键帧摘要"
    if mode == "text" and material_scope in {"full_subtitle", "partial_subtitle"}:
        return "公开字幕学习"
    return "公开简介评论摘要"


def _private_priority_visible(
    meta: dict[str, Any] | None, *, session_scope: str, now: float
) -> tuple[bool, bool]:
    """Return `(visible, is_active_priority_for_scope)` for a watched item or document."""
    if not isinstance(meta, dict):
        return True, False
    p_scope = str(meta.get("private_scope") or "")
    raw_exp = meta.get("private_expires_at")
    exp = (
        float(raw_exp)
        if isinstance(raw_exp, (int, float))
        and not isinstance(raw_exp, bool)
        and math.isfinite(float(raw_exp))
        else 0.0
    )
    if p_scope and exp > now:
        if session_scope and session_scope == p_scope:
            return True, True
        return False, False
    return True, False


class BiliPatrolEngine(BiliAccountProtocolMixin):
    """Autonomous Bilibili patrol, WBI/SPI session manager, and KV persistence engine."""

    _error_cls = BiliClientError
    _rpc_error_types = (PluginRpcError, TimeoutError, OSError)
    _cover_thumb_error_types = (PluginRpcError, TimeoutError, ValueError)
    _account_policy = PLUGIN_ACCOUNT_POLICY

    def __init__(
        self,
        plugin_client: Any,
        http_client: httpx.AsyncClient | None = None,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        public_client: BiliPublicClient | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.client = plugin_client
        self.public_client = public_client
        self.clock = clock
        self.sleep = sleep
        self.rng = rng or random.SystemRandom()

        self.timezone = "Asia/Shanghai"
        self.zone = ZoneInfo(self.timezone)
        self.max_context_bytes = 48_000
        self.node_bili_delegate_enabled = True
        self.node_bili_fallback_local = True
        self.node_connected = False
        self.module_enabled: Callable[[], bool] | bool = True

        self.env_policy = BiliPolicy()
        self.policy = self.env_policy
        self.overridden = False
        self.creds: dict[str, str] = {key: "" for key in CREDENTIAL_KEYS}
        self.refresh_token: str = ""
        self.creds_source = "env"

        self.blocked_until = 0.0
        self.last_error: str | None = None
        self.checked_at: float | None = None
        self.account: dict[str, Any] | None = None
        self.buvid4_device: dict[str, Any] | None = None
        self.last_refresh_check_at: float | None = None
        self.last_refreshed_at: float | None = None
        self.refresh_status: str | None = None
        self._pending_qr: tuple[str, float] | None = None

        self.keys: tuple[str, str] | None = None
        self.credentials_epoch = 0
        self.policy_epoch = 0
        self.last_request = 0.0
        self._has_requested = False

        self.watched_index: dict[str, Any] = {"items": {}, "seeded": False}
        self.supports_patrol_exchange = False
        self.recent_runs: list[dict[str, Any]] = []
        self.actions_log: list[dict[str, Any]] = []
        self.followed_ups: list[dict[str, Any]] = []
        self.dm_cursor: dict[str, Any] = {"owner_bili_uid": "", "last_seqno": 0}
        self.inbox_cursors: dict[str, float] = {"reply_ts": 0.0, "at_ts": 0.0, "like_ts": 0.0}
        self.draft_dates: list[dict[str, Any]] = []
        self._watched_cache: dict[str, dict[str, Any]] = {}
        self._initialized = False
        self._current_activity: str | None = None

        self._owns_http = http_client is None
        self.http = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(
                timeout=15,
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=1),
            )
        )

        self.init_lock = asyncio.Lock()
        self.network_lock = asyncio.Lock()
        self.run_lock = asyncio.Lock()
        self.policy_lock = asyncio.Lock()
        self.state_lock = asyncio.Lock()
        self.patrol_context: ContextVar[tuple[int, int] | None] = ContextVar(
            "bili_patrol_context", default=None
        )
        self.public_read_context: ContextVar[tuple[int, Any] | None] = ContextVar(
            "bili_public_read_context", default=None
        )

    async def close(self) -> None:
        if self._owns_http:
            await self.http.aclose()

    def _is_module_enabled(self) -> bool:
        return (
            bool(self.module_enabled())
            if callable(self.module_enabled)
            else bool(self.module_enabled)
        )

    def _client_connected(self) -> bool:
        return self.client is not None and bool(getattr(self.client, "connected", True))

    def _can_delegate(self) -> bool:
        return bool(
            self.client is not None and self.node_connected and self.node_bili_delegate_enabled
        )

    def _fallback_local(self) -> bool:
        return self.node_bili_fallback_local

    def _has_prior_request(self) -> bool:
        return bool(self._has_requested or self.last_request > 0)

    def _mark_requested(self) -> None:
        self.last_request = time.monotonic()
        self._has_requested = True

    def _max_context_bytes(self) -> int:
        return self.max_context_bytes

    def _extract_error(self, exc: BaseException) -> tuple[str, str]:
        if isinstance(exc, PluginRpcError):
            return exc.code, getattr(exc, "detail", "") or exc.message
        return str(exc) or type(exc).__name__, ""

    _extract_rpc_error = _extract_error

    async def _node_call(self, action: str, params: dict[str, Any]) -> Any:
        return await self.client.node_call(action, params)

    async def _fetch_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        return await bounded_json(self.http, method, url, **kwargs)

    def set_node_connected(self, connected: bool) -> None:
        self.node_connected = bool(connected)
        if self.public_client is not None:
            self.public_client.set_node_connected(self.node_connected)

    def set_module_enabled(self, enabled: bool) -> None:
        self.module_enabled = bool(enabled)
        if self.public_client is not None:
            self.public_client.set_module_enabled(bool(enabled))

    def _secrets(self) -> list[str]:
        return [v for v in self.creds.values() if v]

    def _device_fingerprint(self) -> str:
        raw = json.dumps(
            ["bili-device-credentials", *(self.creds[key] for key in CREDENTIAL_KEYS[:-1])],
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode()
        return hashlib.sha256(raw).hexdigest()

    def patrol_unavailable(self) -> str | None:
        """Return unavailability code matching built-in BilibiliSurfModule semantics."""
        if not self._is_module_enabled():
            return "module_disabled"
        if not self.policy.enabled:
            return "bili_patrol_disabled"
        if not self.creds.get("sessdata"):
            return "bili_credentials_missing"
        if self.blocked_until > self.clock():
            return "bili_account_cooling_down"
        return None

    def _base_read_unavailable(self) -> str | None:
        if not self._is_module_enabled():
            return "module_disabled"
        if not self.policy.enabled:
            return "bili_patrol_disabled"
        if self.blocked_until > self.clock():
            return "bili_account_cooling_down"
        return None

    def compute_unavailable_actions(self) -> dict[str, str | None]:
        base = self._base_read_unavailable()
        search_unavail = base or (None if self.policy.allow_search else "bili_search_disabled")
        trending_unavail = base
        browse_unavail = base or (
            None if self.creds.get("sessdata") else "bili_credentials_missing"
        )
        draft_unavail = (
            "module_disabled"
            if not self._is_module_enabled()
            else ("bili_dynamic_draft_disabled" if not self.policy.allow_dynamic_draft else base)
        )
        return {
            "bili.patrol": self.patrol_unavailable(),
            "bili.search": search_unavail,
            "bili.trending": trending_unavail,
            "bili.browse": browse_unavail,
            "bili.draft_dynamic": draft_unavail,
        }

    def status_snapshot(self) -> dict[str, Any]:
        """Return sanitized runtime status dict pushed to PluginBus."""
        return {
            "autonomous": bool(self.policy.enabled),
            "backend": "local",
            "cn_delegate": bool(self.node_connected and self.node_bili_delegate_enabled),
            "node_connected": bool(self.node_connected),
            "account_mask": mask_account_mid(self.account),
            "coin_balance": self._get_coin_balance(),
            "auto_followed_count": sum(
                1 for item in self.followed_ups if item.get("status") == "active"
            ),
            "cooldown_until": self.blocked_until,
            "last_error": self.last_error,
        }

    async def _push_runtime_status(self, *, current_activity: Any = ...) -> None:
        if current_activity is not ...:
            self._current_activity = current_activity
        if not self._client_connected():
            return
        unavailable = self.compute_unavailable_actions()
        effective_activity = self._current_activity if current_activity is ... else current_activity
        if effective_activity is None and current_activity is ...:
            await self.client.push_status(
                self.status_snapshot(),
                unavailable_actions=unavailable,
            )
        else:
            await self.client.push_status(
                self.status_snapshot(),
                unavailable_actions=unavailable,
                current_activity=effective_activity,
            )

    def _account_state_payload(self) -> dict[str, Any]:
        return {
            "blocked_until": self.blocked_until,
            "last_error": self.last_error,
            "checked_at": self.checked_at,
            "account": self.account,
            "buvid4_device": self.buvid4_device,
            "last_refresh_check_at": self.last_refresh_check_at,
            "last_refreshed_at": self.last_refreshed_at,
            "refresh_status": self.refresh_status,
        }

    async def _save_account_state(self) -> None:
        if self.client is None:
            return
        await self.client.state_set("account_state", self._account_state_payload())

    def _prune_watched_index(self) -> list[str]:
        items: dict[str, dict[str, Any]] = self.watched_index.setdefault("items", {})
        if len(items) <= MAX_WATCHED_INDEX_ENTRIES:
            return []
        evicted: list[str] = []
        # Evict oldest finished entries first, then oldest non-active entries.
        ordered = sorted(
            items.items(),
            key=lambda kv: (
                1 if kv[1].get("status") in {"reading", "analyzing"} else 0,
                0 if kv[1].get("status") in {"done", "skipped"} else 1,
                float(kv[1].get("created") or 0.0),
            ),
        )
        excess = len(items) - MAX_WATCHED_INDEX_ENTRIES
        for bvid, _ in ordered[:excess]:
            items.pop(bvid, None)
            self._watched_cache.pop(bvid, None)
            evicted.append(bvid)
        return evicted

    async def _save_watched_index(self) -> None:
        evicted = self._prune_watched_index()
        if self.client is None:
            return
        await self.client.state_set("watched_index", self.watched_index)
        for bvid in evicted:
            with contextlib.suppress(Exception):
                await self.client.state_delete(f"watched.{bvid}")

    async def _save_recent_runs(self) -> None:
        self.recent_runs = sorted(
            self.recent_runs,
            key=lambda r: float(r.get("created") or 0.0),
            reverse=True,
        )[:MAX_RECENT_RUNS]
        if self.client is not None:
            await self.client.state_set("recent_runs", self.recent_runs)

    async def _save_actions_log(self) -> None:
        self.actions_log = sorted(
            self.actions_log,
            key=lambda a: float(a.get("created") or 0.0),
            reverse=True,
        )[:MAX_ACTIONS_LOG]
        if self.client is not None:
            await self.client.state_set("actions_log", self.actions_log)

    async def _save_followed_ups(self) -> None:
        self.followed_ups = sorted(
            self.followed_ups,
            key=lambda f: float(f.get("followed_at") or 0.0),
            reverse=True,
        )[:100]
        if self.client is not None:
            await self.client.state_set("followed_ups", self.followed_ups)

    async def _save_dm_cursor(self) -> None:
        if self.client is not None:
            await self.client.state_set("dm_cursor", self.dm_cursor)

    async def _save_inbox_cursors(self) -> None:
        if self.client is not None:
            await self.client.state_set("inbox_cursors", self.inbox_cursors)

    async def _save_draft_dates(self) -> None:
        self.draft_dates = sorted(
            self.draft_dates,
            key=lambda d: float(d.get("created") or 0.0),
            reverse=True,
        )[:30]
        if self.client is not None:
            await self.client.state_set("draft_dates", self.draft_dates)

    def _apply_env_defaults(self, raw_env: Any) -> None:
        self.supports_patrol_exchange = (
            isinstance(raw_env, dict) and raw_env.get("supports_patrol_exchange") is True
        )
        if not isinstance(raw_env, dict):
            return
        tz_name, zone = _resolve_timezone(raw_env.get("bot_timezone"))
        self.timezone = tz_name
        self.zone = zone
        if "node_bili_delegate_enabled" in raw_env:
            self.node_bili_delegate_enabled = bool(raw_env["node_bili_delegate_enabled"])
        if "node_bili_fallback_local" in raw_env:
            self.node_bili_fallback_local = bool(raw_env["node_bili_fallback_local"])
        raw_max_ctx = raw_env.get("max_context_bytes")
        if (
            isinstance(raw_max_ctx, int)
            and not isinstance(raw_max_ctx, bool)
            and raw_max_ctx >= 4096
        ):
            self.max_context_bytes = raw_max_ctx

        if isinstance(raw_env.get("policy"), dict):
            try:
                self.env_policy = BiliPolicy.model_validate(raw_env["policy"])
            except ValidationError:
                self.env_policy = BiliPolicy()
        else:
            enabled = bool(raw_env.get("bili_autonomous_enabled", raw_env.get("enabled", False)))
            try:
                self.env_policy = BiliPolicy(
                    enabled=enabled,
                    allow_like=bool(raw_env.get("allow_like", False)),
                    allow_favorite=bool(raw_env.get("allow_favorite", False)),
                    favorite_folder_id=str(raw_env.get("favorite_folder_id", "")),
                    daily_action_limit=int(raw_env.get("daily_action_limit", 1)),
                )
            except (TypeError, ValueError, ValidationError):
                self.env_policy = BiliPolicy(enabled=enabled)

        if self.public_client is not None:
            self.public_client.apply_env_defaults(raw_env)

    def _apply_credentials_payload(self, raw_creds: Any) -> None:
        if not isinstance(raw_creds, dict):
            return
        raw_inner = raw_creds.get("creds")
        creds_map = raw_inner if isinstance(raw_inner, dict) else raw_creds
        parsed = {key: str(creds_map.get(key) or "") for key in CREDENTIAL_KEYS}
        for val in parsed.values():
            validate_cookie(val)
        raw_rt = str(raw_creds.get("refresh_token") or creds_map.get("refresh_token") or "")
        validate_cookie(raw_rt)
        self.creds = parsed
        self.refresh_token = raw_rt
        src = str(raw_creds.get("source") or "sqlite").strip()
        self.creds_source = src if src in {"env", "sqlite"} else "sqlite"

    def _apply_account_state_payload(self, raw_state: Any) -> None:
        if not isinstance(raw_state, dict):
            return
        raw_blocked = raw_state.get("blocked_until", 0.0)
        self.blocked_until = (
            float(raw_blocked)
            if isinstance(raw_blocked, (int, float))
            and not isinstance(raw_blocked, bool)
            and math.isfinite(float(raw_blocked))
            and float(raw_blocked) >= 0.0
            else 0.0
        )
        raw_err = raw_state.get("last_error")
        self.last_error = str(raw_err) if isinstance(raw_err, str) and raw_err else None
        raw_checked = raw_state.get("checked_at")
        self.checked_at = (
            float(raw_checked)
            if isinstance(raw_checked, (int, float))
            and not isinstance(raw_checked, bool)
            and math.isfinite(float(raw_checked))
            else None
        )
        raw_acc = raw_state.get("account")
        self.account = dict(raw_acc) if isinstance(raw_acc, dict) and raw_acc.get("mid") else None
        raw_dev = raw_state.get("buvid4_device")
        self.buvid4_device = dict(raw_dev) if isinstance(raw_dev, dict) else None
        raw_rcheck = raw_state.get("last_refresh_check_at")
        self.last_refresh_check_at = (
            float(raw_rcheck)
            if isinstance(raw_rcheck, (int, float))
            and not isinstance(raw_rcheck, bool)
            and math.isfinite(float(raw_rcheck))
            else None
        )
        raw_refreshed = raw_state.get("last_refreshed_at")
        self.last_refreshed_at = (
            float(raw_refreshed)
            if isinstance(raw_refreshed, (int, float))
            and not isinstance(raw_refreshed, bool)
            and math.isfinite(float(raw_refreshed))
            else None
        )
        raw_rstatus = raw_state.get("refresh_status")
        self.refresh_status = (
            str(raw_rstatus) if isinstance(raw_rstatus, str) and raw_rstatus else None
        )

    async def _import_watched_seed(self, seed: Any) -> None:
        if not isinstance(seed, dict):
            self.watched_index = {"items": {}, "seeded": True}
            await self._save_watched_index()
            return

        items: dict[str, dict[str, Any]] = {}
        raw_watched = seed.get("watched")
        if raw_watched is None:
            raw_watched = seed.get("history")
        if raw_watched is None:
            raw_watched = seed.get("items")

        watched_rows: list[dict[str, Any]] = []
        if isinstance(raw_watched, dict):
            for bv, row in raw_watched.items():
                if isinstance(row, dict):
                    watched_rows.append({"bvid": bv, **row})
        elif isinstance(raw_watched, list):
            watched_rows = [row for row in raw_watched if isinstance(row, dict)]

        actions_by_bv: dict[str, list[str]] = {}
        raw_actions = (
            seed.get("actions") if seed.get("actions") is not None else seed.get("actions_log")
        )
        imported_actions: list[dict[str, Any]] = []
        if isinstance(raw_actions, list):
            for act in raw_actions:
                if not isinstance(act, dict):
                    continue
                bvid = str(act.get("bvid") or "")
                kind = str(act.get("kind") or "")
                status = str(act.get("status") or "done")
                day = str(act.get("day") or "")
                created = float(act.get("created") or 0.0)
                if not re.fullmatch(BVID, bvid) or not kind:
                    continue
                imported_actions.append(
                    {
                        "day": day or self.local(created).date().isoformat(),
                        "bvid": bvid,
                        "kind": kind,
                        "status": status,
                        "created": created,
                    }
                )
                if status == "done":
                    actions_by_bv.setdefault(bvid, []).append(kind)

        for row in watched_rows:
            bvid = str(row.get("bvid") or "")
            if not re.fullmatch(BVID, bvid):
                continue
            status = str(row.get("status") or "done")
            created = float(row.get("created") or 0.0)
            run_id = str(row.get("run_id") or "seed")
            attempts = int(row.get("attempts") or 1)
            retry_after = row.get("retry_after")
            summary = str(row.get("summary") or "")
            row_actions = list(
                dict.fromkeys(
                    [*(str(a) for a in (row.get("actions") or [])), *actions_by_bv.get(bvid, [])]
                )
            )
            has_summary = bool(summary)
            if status == "done" and not has_summary and "summary" in row:
                status = "uncertain"
            items[bvid] = {
                "status": status,
                "run_id": run_id,
                "created": created,
                "attempts": max(1, attempts),
                "retry_after": (
                    float(retry_after) if isinstance(retry_after, (int, float)) else None
                ),
                "actions": sorted(row_actions),
                "has_summary": has_summary,
            }
            if summary:
                doc = {
                    "bvid": bvid,
                    "created": created,
                    "summary": summary,
                    "actions": sorted(row_actions),
                }
                self._watched_cache[bvid] = doc
                await self.client.state_set(f"watched.{bvid}", doc)

        raw_runs = seed.get("runs") if seed.get("runs") is not None else seed.get("recent_runs")
        imported_runs: list[dict[str, Any]] = []
        if isinstance(raw_runs, list):
            for run in raw_runs:
                if not isinstance(run, dict):
                    continue
                created = float(run.get("created") or 0.0)
                run_id = str(run.get("id") or uuid.uuid4().hex)
                day = str(run.get("day") or self.local(created).date().isoformat())
                slot = str(run.get("slot") or f"manual-{run_id}")
                status = str(run.get("status") or "done")
                reason = str(run["reason"]) if run.get("reason") is not None else None
                imported_runs.append(
                    {
                        "id": run_id,
                        "day": day,
                        "slot": slot,
                        "status": status,
                        "created": created,
                        "reason": reason,
                    }
                )

        self.watched_index = {"items": items, "seeded": True}
        if imported_runs:
            self.recent_runs = imported_runs
        if imported_actions:
            self.actions_log = imported_actions

    def _recover_stuck_state(self) -> bool:
        changed = False
        now = self.clock()

        for run in self.recent_runs:
            if run.get("status") == "working":
                run["status"] = "abandoned"
                changed = True

        for act in self.actions_log:
            if act.get("status") == "sending":
                act["status"] = "uncertain"
                changed = True

        for item in self.watched_index.get("items", {}).values():
            st = item.get("status")
            if st == "attempted" or (st == "done" and item.get("has_summary") is False):
                item["status"] = "uncertain"
                changed = True
            elif st == "reading":
                attempts = int(item.get("attempts") or 0)
                if attempts > 0:
                    item["status"] = "retryable"
                    item["retry_after"] = (
                        max(now + READ_RETRY_SECONDS, self.blocked_until)
                        if attempts < MAX_READ_ATTEMPTS
                        else None
                    )
                else:
                    item["status"] = "uncertain"
                changed = True
            elif st == "analyzing":
                item["status"] = "uncertain"
                changed = True

        return changed

    async def initialize(self) -> None:
        """Load KV state, migrate legacy watched_seed if absent, and recover interrupted work."""
        async with self.init_lock:
            env_defaults = await self.client.state_get("env_defaults")
            self._apply_env_defaults(env_defaults)

            raw_policy = await self.client.state_get("policy")
            if isinstance(raw_policy, dict):
                self.policy = BiliPolicy.model_validate(strip_legacy_policy_fields(raw_policy))
                self.overridden = True
            else:
                self.policy = self.env_policy
                self.overridden = False

            raw_creds = await self.client.state_get("credentials")
            if raw_creds is not None:
                self._apply_credentials_payload(raw_creds)

            raw_account = await self.client.state_get("account_state")
            if raw_account is not None:
                self._apply_account_state_payload(raw_account)

            raw_index = await self.client.state_get("watched_index")
            seeded_now = False
            if raw_index is None:
                raw_seed = await self.client.state_get("watched_seed")
                await self._import_watched_seed(raw_seed)
                seeded_now = True
            elif isinstance(raw_index, dict):
                items = raw_index.get("items")
                self.watched_index = {
                    "items": dict(items) if isinstance(items, dict) else {},
                    "seeded": bool(raw_index.get("seeded", True)),
                }
                raw_runs = await self.client.state_get("recent_runs")
                if isinstance(raw_runs, list):
                    self.recent_runs = [dict(r) for r in raw_runs if isinstance(r, dict)]
                raw_actions = await self.client.state_get("actions_log")
                if isinstance(raw_actions, list):
                    self.actions_log = [dict(a) for a in raw_actions if isinstance(a, dict)]

            recovered = False
            if not self.run_lock.locked():
                recovered = self._recover_stuck_state()

            if seeded_now or recovered:
                await self._save_watched_index()
                await self._save_recent_runs()
                await self._save_actions_log()

            raw_follows = await self.client.state_get("followed_ups")
            if isinstance(raw_follows, list):
                self.followed_ups = [dict(f) for f in raw_follows if isinstance(f, dict)]
            raw_dm_cur = await self.client.state_get("dm_cursor")
            if isinstance(raw_dm_cur, dict):
                uid = str(raw_dm_cur.get("owner_bili_uid") or "")
                raw_seq = raw_dm_cur.get("last_seqno", 0)
                seq = (
                    int(raw_seq)
                    if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 0
                    else 0
                )
                self.dm_cursor = {"owner_bili_uid": uid, "last_seqno": seq}
            raw_inbox_cur = await self.client.state_get("inbox_cursors")
            if isinstance(raw_inbox_cur, dict):
                for key in ("reply_ts", "at_ts", "like_ts"):
                    val = raw_inbox_cur.get(key)
                    if (
                        isinstance(val, (int, float))
                        and not isinstance(val, bool)
                        and math.isfinite(float(val))
                        and val >= 0
                    ):
                        self.inbox_cursors[key] = float(val)
            raw_drafts = await self.client.state_get("draft_dates")
            if isinstance(raw_drafts, list):
                self.draft_dates = [dict(d) for d in raw_drafts if isinstance(d, dict)]

            self._initialized = True

    async def set_policy(self, value_or_none: BiliPolicy | dict[str, Any] | None) -> dict[str, Any]:
        """Persist or reset autonomous patrol policy in encrypted KV."""
        async with self.policy_lock:
            if value_or_none is None:
                await self.client.state_delete("policy")
                self.policy, self.overridden = self.env_policy, False
            else:
                parsed = (
                    value_or_none
                    if isinstance(value_or_none, BiliPolicy)
                    else BiliPolicy.model_validate(value_or_none)
                )
                await self.client.state_set("policy", parsed.model_dump())
                self.policy, self.overridden = parsed, True
            self.policy_epoch += 1
        await self._push_runtime_status()
        return await self.status()

    async def update_credentials(
        self, update_dict: CredentialUpdate | dict[str, Any]
    ) -> dict[str, Any]:
        """Update or clear Bilibili small-account cookies in encrypted KV."""
        update = (
            update_dict
            if isinstance(update_dict, CredentialUpdate)
            else CredentialUpdate.model_validate(update_dict)
        )
        async with self.policy_lock, self.network_lock:
            value = merge_credentials(self.creds, update)
            new_rt = "" if update.clear else (update.refresh_token or self.refresh_token)
            await self.client.state_set(
                "credentials",
                {"creds": value, "refresh_token": new_rt, "source": "sqlite"},
            )
            self.checked_at = None
            self.account = None
            self.buvid4_device = None
            if update.clear:
                self.last_refresh_check_at = None
                self.last_refreshed_at = None
                self.refresh_status = None
            elif update.refresh_token:
                self.refresh_status = "ready"
            if update.clear_cooldown:
                self.blocked_until = 0.0
                self.last_error = None
            await self._save_account_state()
            self.creds, self.refresh_token, self.creds_source, self.keys = (
                value,
                new_rt,
                "sqlite",
                None,
            )
            self.credentials_epoch += 1
        await self._push_runtime_status()
        return await self.status()

    async def _local_passport_http(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        headers: dict[str, str],
        max_bytes: int,
    ) -> tuple[int, bytes, list[str]]:
        try:
            async with self.http.stream(
                method,
                url,
                params=params,
                data=data,
                headers=headers,
                follow_redirects=False,
            ) as response:
                if 300 <= response.status_code < 400:
                    raise BiliClientError("redirect_not_allowed")
                buf = bytearray()
                async for chunk in response.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise BiliClientError("upstream_body_too_large")
                return response.status_code, bytes(buf), response.headers.get_list("set-cookie")
        except BiliClientError:
            raise
        except httpx.HTTPError:
            raise BiliClientError("bili_account_unavailable") from None

    async def _local_qr_generate(self) -> dict[str, Any]:
        status_code, body, _ = await self._local_passport_http(
            "GET",
            PASSPORT_ORIGIN + QR_GENERATE_PATH,
            headers=dict(PASSPORT_HEADERS),
            max_bytes=65_536,
        )
        if status_code >= 400:
            raise BiliClientError("bili_qr_generate_failed")
        try:
            obj = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise BiliClientError("bili_qr_generate_failed") from None
        if (
            not isinstance(obj, dict)
            or obj.get("code") != 0
            or not isinstance(obj.get("data"), dict)
        ):
            raise BiliClientError("bili_qr_generate_failed")
        qr_key = obj["data"].get("qrcode_key")
        qr_url = validate_qr_url(obj["data"].get("url"))
        if not isinstance(qr_key, str) or not QR_KEY_RE.fullmatch(qr_key) or qr_url is None:
            raise BiliClientError("bili_qr_generate_failed")
        return {"qrcode_key": qr_key, "url": qr_url}

    async def _local_qr_poll(self, qrcode_key: str) -> dict[str, Any]:
        status_code, body, set_cookies = await self._local_passport_http(
            "GET",
            PASSPORT_ORIGIN + QR_POLL_PATH,
            params={"qrcode_key": qrcode_key},
            headers=dict(PASSPORT_HEADERS),
            max_bytes=65_536,
        )
        if status_code >= 400:
            raise BiliClientError("bili_qr_poll_failed")
        try:
            obj = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise BiliClientError("bili_qr_poll_failed") from None
        if (
            not isinstance(obj, dict)
            or obj.get("code") != 0
            or not isinstance(obj.get("data"), dict)
        ):
            raise BiliClientError("bili_qr_poll_failed")
        data = obj["data"]
        poll_code = data.get("code")
        if poll_code == 86101:
            return {"status": "waiting"}
        if poll_code == 86090:
            return {"status": "scanned"}
        if poll_code == 86038:
            return {"status": "expired"}
        if poll_code != 0:
            raise BiliClientError("bili_qr_poll_failed")
        merged = extract_bili_url_cookies(data.get("url"))
        merged.update(extract_bili_set_cookies(set_cookies))
        if not merged.get("sessdata") or not merged.get("bili_jct"):
            raise BiliClientError("bili_qr_cookies_missing")
        raw_rt = str(data.get("refresh_token") or "").strip()
        refresh_token = raw_rt if is_valid_token_value(raw_rt, max_len=256) else ""
        return {
            "status": "confirmed",
            "cookies": {k: merged.get(k, "") for k in CREDENTIAL_KEYS},
            "refresh_token": refresh_token,
        }

    async def _local_cookie_refresh(
        self, cookies: dict[str, str], old_refresh_token: str
    ) -> dict[str, Any]:
        old_jct = cookies.get("bili_jct", "")
        cookie_hdr = "; ".join(
            f"{COOKIE_NAMES[k]}={cookies[k]}" for k in CREDENTIAL_KEYS if cookies.get(k)
        )
        old_headers = {**PASSPORT_HEADERS, "Cookie": cookie_hdr}

        status_code, body, _ = await self._local_passport_http(
            "GET",
            PASSPORT_ORIGIN + COOKIE_INFO_PATH,
            params={"csrf": old_jct},
            headers=old_headers,
            max_bytes=65_536,
        )
        if status_code == 401:
            raise BiliClientError("bili_cookie_expired")
        if status_code in {412, 429}:
            raise BiliClientError("bili_account_risk")
        if status_code >= 400:
            raise BiliClientError("bili_refresh_unavailable")
        try:
            info_obj = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise BiliClientError("bili_refresh_unavailable") from None
        info_code = info_obj.get("code") if isinstance(info_obj, dict) else None
        if info_code == -101:
            raise BiliClientError("bili_cookie_expired")
        if info_code in {-352, -412}:
            raise BiliClientError("bili_account_risk")
        if info_code != 0 or not isinstance(info_obj.get("data"), dict):
            raise BiliClientError("bili_refresh_unavailable")
        info_data = info_obj["data"]
        if not info_data.get("refresh"):
            return {"refreshed": False, "needs_refresh": False, "reason": "fresh"}

        raw_ts = info_data.get("timestamp")
        ts_ms = (
            int(raw_ts)
            if isinstance(raw_ts, int) and not isinstance(raw_ts, bool) and raw_ts > 0
            else int(self.clock() * 1000)
        )
        cpath = correspond_path(ts_ms)
        c_status, c_body, _ = await self._local_passport_http(
            "GET",
            WEB_ORIGIN + CORRESPOND_PREFIX + cpath,
            headers=old_headers,
            max_bytes=262_144,
        )
        if c_status == 401:
            raise BiliClientError("bili_cookie_expired")
        if c_status in {412, 429}:
            raise BiliClientError("bili_account_risk")
        if c_status >= 400:
            raise BiliClientError("bili_refresh_unavailable")
        refresh_csrf = extract_refresh_csrf(c_body.decode("utf-8", errors="ignore"))
        if not refresh_csrf:
            raise BiliClientError("bili_refresh_csrf_missing")

        r_status, r_body, r_set_cookies = await self._local_passport_http(
            "POST",
            PASSPORT_ORIGIN + COOKIE_REFRESH_PATH,
            data={
                "csrf": old_jct,
                "refresh_csrf": refresh_csrf,
                "source": "main_web",
                "refresh_token": old_refresh_token,
            },
            headers=old_headers,
            max_bytes=65_536,
        )
        if r_status == 401:
            raise BiliClientError("bili_cookie_expired")
        if r_status in {412, 429}:
            raise BiliClientError("bili_account_risk")
        if r_status >= 400:
            raise BiliClientError("bili_refresh_failed")
        try:
            r_obj = json.loads(r_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise BiliClientError("bili_refresh_failed") from None
        r_code = r_obj.get("code") if isinstance(r_obj, dict) else None
        if r_code == -101:
            raise BiliClientError("bili_cookie_expired")
        if r_code in {-352, -412}:
            raise BiliClientError("bili_account_risk")
        if r_code != 0 or not isinstance(r_obj.get("data"), dict):
            raise BiliClientError("bili_refresh_failed")

        extracted = extract_bili_set_cookies(r_set_cookies)
        new_sess = extracted.get("sessdata", "")
        new_jct = extracted.get("bili_jct", "")
        new_rt = str(r_obj["data"].get("refresh_token") or "").strip()
        if not new_sess or not new_jct or not is_valid_token_value(new_rt, max_len=256):
            raise BiliClientError("bili_refresh_incomplete")
        new_cookies = {
            "sessdata": new_sess,
            "bili_jct": new_jct,
            "buvid3": extracted.get("buvid3") or cookies.get("buvid3", ""),
            "buvid4": extracted.get("buvid4") or cookies.get("buvid4", ""),
        }
        new_hdr = {
            **PASSPORT_HEADERS,
            "Cookie": "; ".join(
                f"{COOKIE_NAMES[k]}={new_cookies[k]}" for k in CREDENTIAL_KEYS if new_cookies.get(k)
            ),
        }
        confirmed = False
        try:
            cf_status, cf_body, _ = await self._local_passport_http(
                "POST",
                PASSPORT_ORIGIN + COOKIE_CONFIRM_PATH,
                data={"csrf": new_jct, "refresh_token": old_refresh_token},
                headers=new_hdr,
                max_bytes=65_536,
            )
            if cf_status < 400:
                cf_obj = json.loads(cf_body.decode("utf-8"))
                confirmed = isinstance(cf_obj, dict) and cf_obj.get("code") == 0
        except (BiliClientError, UnicodeDecodeError, json.JSONDecodeError):
            confirmed = False
        return {
            "refreshed": True,
            "needs_refresh": True,
            "confirmed": confirmed,
            "cookies": new_cookies,
            "refresh_token": new_rt,
        }

    async def qr_start(self) -> dict[str, Any]:
        """Generate a Bilibili Web QR login session via CN node (or local fallback)."""
        used_node = False
        async with self.network_lock:
            if self._can_delegate():
                try:
                    raw = await self._node_call("bili.qr_generate", {})
                    used_node = True
                except PluginRpcError as exc:
                    if (
                        exc.code in PLUGIN_ACCOUNT_POLICY.transport_errors
                        and self._fallback_local()
                    ):
                        raw = await self._local_qr_generate()
                    else:
                        raise BiliClientError(exc.code or "bili_qr_generate_failed") from None
            elif self._fallback_local():
                raw = await self._local_qr_generate()
            else:
                raise BiliClientError("node_disconnected")

        if not isinstance(raw, dict):
            raise BiliClientError("bili_qr_generate_failed")
        qr_key = raw.get("qrcode_key")
        qr_url = validate_qr_url(raw.get("url"))
        if not isinstance(qr_key, str) or not QR_KEY_RE.fullmatch(qr_key) or qr_url is None:
            raise BiliClientError("bili_qr_generate_failed")

        qr_modules = encode_qr_matrix(qr_url)
        now = self.clock()
        async with self.policy_lock:
            self._pending_qr = (qr_key, now + QR_SESSION_TTL_SECONDS)
        return {
            "qrcode_key": qr_key,
            "qr_modules": qr_modules,
            "expires_in": int(QR_SESSION_TTL_SECONDS),
            "via_cn_node": used_node,
        }

    async def qr_poll(self, qrcode_key: str) -> dict[str, Any]:
        """Poll an active server-issued Bilibili QR session and persist credentials on login."""
        if not isinstance(qrcode_key, str) or not QR_KEY_RE.fullmatch(qrcode_key):
            raise BiliClientError("invalid_admin_input")
        now = self.clock()
        async with self.policy_lock:
            pending = self._pending_qr
            if pending is None or pending[0] != qrcode_key:
                return {"status": "expired"}
            if pending[1] <= now:
                self._pending_qr = None
                return {"status": "expired"}

        async with self.network_lock:
            if self._can_delegate():
                try:
                    raw = await self._node_call("bili.qr_poll", {"qrcode_key": qrcode_key})
                except PluginRpcError as exc:
                    if (
                        exc.code in PLUGIN_ACCOUNT_POLICY.transport_errors
                        and self._fallback_local()
                    ):
                        raw = await self._local_qr_poll(qrcode_key)
                    else:
                        raise BiliClientError(exc.code or "bili_qr_poll_failed") from None
            elif self._fallback_local():
                raw = await self._local_qr_poll(qrcode_key)
            else:
                raise BiliClientError("node_disconnected")

        if not isinstance(raw, dict):
            raise BiliClientError("bili_qr_poll_failed")
        status = str(raw.get("status") or "")
        if status in {"waiting", "scanned"}:
            return {"status": status}
        if status == "expired":
            async with self.policy_lock:
                if self._pending_qr and self._pending_qr[0] == qrcode_key:
                    self._pending_qr = None
            return {"status": "expired"}
        if status != "confirmed":
            raise BiliClientError("bili_qr_poll_failed")

        raw_cookies = raw.get("cookies") if isinstance(raw.get("cookies"), dict) else {}
        new_creds = {key: str(raw_cookies.get(key) or "") for key in CREDENTIAL_KEYS}
        for val in new_creds.values():
            validate_cookie(val)
        if not new_creds["sessdata"] or not new_creds["bili_jct"]:
            raise BiliClientError("bili_qr_cookies_missing")
        new_rt = str(raw.get("refresh_token") or "").strip()
        if new_rt:
            validate_cookie(new_rt)

        async with self.policy_lock:
            if self._pending_qr and self._pending_qr[0] == qrcode_key:
                self._pending_qr = None
            merged = {
                key: new_creds[key]
                or (self.creds.get(key, "") if key in {"buvid3", "buvid4"} else "")
                for key in CREDENTIAL_KEYS
            }
            await self.client.state_set(
                "credentials",
                {"creds": merged, "refresh_token": new_rt, "source": "sqlite"},
            )
            self.creds = merged
            self.refresh_token = new_rt
            self.creds_source = "sqlite"
            self.keys = None
            self.account = None
            self.checked_at = None
            self.buvid4_device = None
            self.blocked_until = 0.0
            self.last_error = None
            self.last_refresh_check_at = self.clock()
            self.refresh_status = "ready" if new_rt else "no_refresh_token"
            self.credentials_epoch += 1
            await self._save_account_state()

        # Best-effort immediate nav verification to populate account_mask and WBI keys.
        account_mask: str | None = None
        try:
            nav_res = await self.nav()
            account_mask = nav_res.get("account_mask")
        except Exception:
            await self._push_runtime_status()
        return {
            "status": "confirmed",
            "account_mask": account_mask or mask_account_mid(self.account),
            "has_refresh_token": bool(new_rt),
        }

    async def maybe_refresh_cookie(self, *, force: bool = False) -> dict[str, Any]:
        """Check Bilibili cookie refresh status and rotate cookies via refresh_token if needed."""
        now = self.clock()
        async with self.policy_lock:
            creds_snap = dict(self.creds)
            rt_snap = self.refresh_token
            epoch_snap = self.credentials_epoch
            last_check = self.last_refresh_check_at

        if not creds_snap.get("sessdata") or not creds_snap.get("bili_jct"):
            if force:
                raise BiliClientError("bili_account_unavailable")
            return {"status": "skipped", "refreshed": False, "reason": "no_credentials"}
        if not rt_snap:
            async with self.policy_lock:
                if self.credentials_epoch == epoch_snap:
                    self.refresh_status = "no_refresh_token"
            return {"status": "skipped", "refreshed": False, "reason": "no_refresh_token"}
        if (
            not force
            and last_check is not None
            and (now - last_check) < COOKIE_REFRESH_CHECK_INTERVAL
        ):
            return {"status": "skipped", "refreshed": False, "reason": "recently_checked"}

        try:
            async with self.network_lock:
                if self._can_delegate():
                    try:
                        res = await self._node_call(
                            "bili.cookie_refresh",
                            {"cookies": creds_snap, "refresh_token": rt_snap},
                        )
                    except PluginRpcError as exc:
                        code = exc.code or "bili_refresh_unavailable"
                        if code in RISK_CODES:
                            raise BiliClientError(code) from None
                        if (
                            code in PLUGIN_ACCOUNT_POLICY.transport_errors
                            and self._fallback_local()
                        ):
                            res = await self._local_cookie_refresh(creds_snap, rt_snap)
                        else:
                            raise BiliClientError(code) from None
                elif self._fallback_local():
                    res = await self._local_cookie_refresh(creds_snap, rt_snap)
                else:
                    raise BiliClientError("node_disconnected")
        except BiliClientError as exc:
            if exc.code in RISK_CODES:
                await self._risk(exc.code)
            async with self.policy_lock:
                if self.credentials_epoch == epoch_snap:
                    self.refresh_status = exc.code
                    await self._save_account_state()
            raise

        if not isinstance(res, dict):
            raise BiliClientError("bili_refresh_unavailable")

        if not res.get("refreshed"):
            async with self.policy_lock:
                if self.credentials_epoch == epoch_snap:
                    self.last_refresh_check_at = self.clock()
                    self.refresh_status = "fresh"
                    await self._save_account_state()
            return {"status": "fresh", "refreshed": False, "reason": "fresh"}

        raw_new = res.get("cookies") if isinstance(res.get("cookies"), dict) else {}
        new_creds = {
            key: str(raw_new.get(key) or creds_snap.get(key, "")) for key in CREDENTIAL_KEYS
        }
        for val in new_creds.values():
            validate_cookie(val)
        new_rt = str(res.get("refresh_token") or "").strip()
        if not new_creds["sessdata"] or not new_creds["bili_jct"] or not new_rt:
            raise BiliClientError("bili_refresh_incomplete")
        validate_cookie(new_rt)

        async with self.policy_lock:
            if self.credentials_epoch != epoch_snap:
                return {"status": "stale", "refreshed": False, "reason": "credentials_changed"}
            await self.client.state_set(
                "credentials",
                {"creds": new_creds, "refresh_token": new_rt, "source": "sqlite"},
            )
            now_done = self.clock()
            self.creds = new_creds
            self.refresh_token = new_rt
            self.creds_source = "sqlite"
            self.keys = None
            self.blocked_until = 0.0
            self.last_error = None
            self.last_refresh_check_at = now_done
            self.last_refreshed_at = now_done
            self.refresh_status = "refreshed"
            self.credentials_epoch += 1
            await self._save_account_state()

        await self._push_runtime_status()
        log.info(
            "event=bili_cookie_refreshed confirmed=%s",
            bool(res.get("confirmed")),
        )
        return {
            "status": "refreshed",
            "refreshed": True,
            "confirmed": bool(res.get("confirmed")),
        }

    async def _risk(self, reason: str) -> None:
        self.blocked_until = self.clock() + RISK_COOLDOWN_SECONDS
        self.last_error = reason
        await self._save_account_state()
        with contextlib.suppress(Exception):
            await self._push_runtime_status()
        if self._client_connected():
            try:
                await self.client.notify_owner(
                    "BOISER，小号巡逻遇到凭证过期或平台风控，已暂停 12 小时喵。"
                    "请先登录 B 站检查状态，再在后台更新凭证喵。",
                    code="bili_account_" + reason,
                )
            except Exception:
                log.info("event=bili_account_alert_failed")
        raise BiliClientError(reason)

    async def trigger_risk(self, reason: str = "bili_account_risk") -> dict[str, Any]:
        """Record a 12-hour risk cooldown from an external caller (e.g. VideoWatch)."""
        safe_reason = reason if reason in RISK_CODES else "bili_account_risk"
        try:
            await self._risk(safe_reason)
        except BiliClientError:
            pass
        return {"cooldown_until": self.blocked_until, "last_error": self.last_error}

    async def _ensure_buvid4_locked(self) -> None:
        """Best-effort SPI `buvid4` lookup under network_lock, persisted before HTTP call."""
        if self.creds["buvid4"] or not (self.creds["sessdata"] and self.creds["bili_jct"]):
            return
        await self._ensure_request_current()
        fingerprint = self._device_fingerprint()
        if self.buvid4_device and self.buvid4_device.get("fingerprint") == fingerprint:
            return
        self.buvid4_device = {
            "fingerprint": fingerprint,
            "attempted_at": self.clock(),
            "status": "attempted",
        }
        await self._save_account_state()
        await self._pace_request()

        status, value = await self._fetch_spi_buvid4()
        if value:
            updated = {**self.creds, "buvid4": value}
            await self.client.state_set("credentials", {"creds": updated, "source": "sqlite"})
            self.creds, self.creds_source = updated, "sqlite"
        if self.buvid4_device and self.buvid4_device.get("fingerprint") == fingerprint:
            self.buvid4_device["status"] = status
        await self._save_account_state()

    async def ensure_buvid4(self, guard: Callable[[], Any] | None = None) -> dict[str, str]:
        """Refresh `buvid4` if missing and return current Bilibili cookie dictionary."""
        return await self._guarded_credentials_snapshot(guard=guard)

    async def nav(self) -> dict[str, str]:
        """Validate account session via `/x/web-interface/nav` and refresh WBI keys."""
        epoch, mid, keys, coin_balance = await self._fetch_nav_identity()
        async with self.policy_lock:
            self._ensure_current(epoch=epoch)
            self.keys = keys
            acc: dict[str, Any] = {"mid": mid}
            if coin_balance is not None:
                acc["coin_balance"] = coin_balance
            self.account = acc
            self.checked_at = self.clock()
            self.last_error = None
            await self._save_account_state()
        await self._push_runtime_status()
        return {"status": "valid", "account_mask": "…" + mid[-4:]}

    async def _on_coin_spent(self, spent: int) -> None:
        await super()._on_coin_spent(spent)
        await self._save_account_state()

    def _blocked_candidates(self, bvids: list[str], now: float) -> set[str]:
        items = self.watched_index.get("items", {})
        blocked: set[str] = set()
        for bv in bvids:
            entry = items.get(bv)
            if not entry:
                continue
            retry_after = entry.get("retry_after")
            attempts = int(entry.get("attempts") or 0)
            is_retry_ready = (
                entry.get("status") == "retryable"
                and retry_after is not None
                and float(retry_after) <= now
                and attempts < MAX_READ_ATTEMPTS
            )
            if not is_retry_ready:
                blocked.add(bv)
        return blocked

    _get_blocked_candidates = _blocked_candidates

    def _actions_for_day(self, day: str, kinds: frozenset[str] | None = None) -> int:
        if kinds is None:
            return sum(1 for item in self.actions_log if item.get("day") == day)
        return sum(
            1 for item in self.actions_log if item.get("day") == day and item.get("kind") in kinds
        )

    def _has_action(self, bvid: str, kind: str) -> bool:
        return any(
            item.get("bvid") == bvid and item.get("kind") == kind for item in self.actions_log
        )

    async def _is_patrol_hard_stopped(self) -> bool:
        return bool((await self.client.ai_budget_check("patrol")).get("hard_stop"))

    async def _count_day_actions(self, day: str) -> int:
        return self._actions_for_day(day)

    async def _count_day_actions_by_kinds(
        self, day: str, kinds: frozenset[str] | None = None
    ) -> int:
        return self._actions_for_day(day, kinds)

    async def _begin_interaction_action(
        self, bvid: str, kind: str, daily_limit: int
    ) -> tuple[str, Any]:
        return await self._begin_kind_interaction_action(bvid, kind, daily_limit, limit_kinds=None)

    async def _begin_kind_interaction_action(
        self,
        target: str,
        kind: str,
        daily_limit: int,
        *,
        limit_kinds: frozenset[str] | None = None,
    ) -> tuple[str, Any]:
        day = self.local().date().isoformat()
        if self._has_action(target, kind):
            return "skip", None
        if self._actions_for_day(day, limit_kinds) >= daily_limit:
            return "limit", None
        entry = {
            "day": day,
            "bvid": target,
            "kind": kind,
            "status": "sending",
            "created": self.clock(),
        }
        self.actions_log.insert(0, entry)
        await self._save_actions_log()
        return "ok", entry

    async def _count_active_auto_follows(self) -> int:
        return sum(1 for item in self.followed_ups if item.get("status") == "active")

    async def _record_auto_follow(
        self, *, mid: str, uname: str, reason: str, source_bvid: str
    ) -> None:
        now = self.clock()
        for existing in self.followed_ups:
            if str(existing.get("mid")) == mid:
                existing.update(
                    {
                        "uname": uname or existing.get("uname", ""),
                        "reason": reason or existing.get("reason", ""),
                        "source_bvid": source_bvid or existing.get("source_bvid", ""),
                        "followed_at": now,
                        "status": "active",
                    }
                )
                await self._save_followed_ups()
                await self._push_runtime_status()
                return
        self.followed_ups.insert(
            0,
            {
                "mid": mid,
                "uname": uname,
                "reason": reason,
                "source_bvid": source_bvid,
                "followed_at": now,
                "status": "active",
            },
        )
        await self._save_followed_ups()
        await self._push_runtime_status()

    async def list_follows(self) -> dict[str, Any]:
        """Return persisted auto-followed UP records and configured cap."""
        active_count = sum(1 for item in self.followed_ups if item.get("status") == "active")
        return {
            "items": [dict(item) for item in self.followed_ups],
            "total": active_count,
            "max_total": self.policy.max_auto_follow_total,
        }

    async def unfollow_up(self, mid: str) -> dict[str, Any]:
        """Unfollow a Bilibili UP via ``/x/relation/modify`` (``act=2``) and update KV."""
        clean_mid = str(mid or "").strip()
        if not MID_RE.fullmatch(clean_mid):
            raise BiliClientError("invalid_mid")
        self._ensure_current()
        if not self.creds.get("bili_jct"):
            raise BiliClientError("bili_csrf_missing")
        await self._request(
            RELATION_MODIFY_PATH,
            post={
                "fid": clean_mid,
                "act": 2,
                "re_src": 11,
                "csrf": self.creds["bili_jct"],
            },
        )
        now = self.clock()
        matched = False
        for item in self.followed_ups:
            if str(item.get("mid")) == clean_mid:
                item["status"] = "unfollowed"
                item["unfollowed_at"] = now
                matched = True
                break
        if not matched:
            self.followed_ups.insert(
                0,
                {
                    "mid": clean_mid,
                    "uname": "",
                    "reason": "",
                    "source_bvid": "",
                    "followed_at": now,
                    "unfollowed_at": now,
                    "status": "unfollowed",
                },
            )
        await self._save_followed_ups()
        await self._push_runtime_status()
        return {"ok": True, "mid": clean_mid, "status": "unfollowed"}

    async def draft_dynamic(
        self,
        *,
        text: str,
        source: str = "patrol",
        topic_hint: str = "",
        source_ref: str = "",
        images: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Create a kernel ``pending_approval`` dynamic draft; NEVER publishes directly."""
        self._ensure_current()
        if not self.policy.allow_dynamic_draft:
            raise BiliClientError("bili_dynamic_draft_disabled")
        cleaned = clean_text(text)[:500]
        if not cleaned:
            raise BiliClientError("invalid_draft_text")
        day = self.local().date().isoformat()
        today_count = sum(1 for d in self.draft_dates if d.get("day") == day)
        if today_count >= self.policy.daily_draft_limit:
            raise BiliClientError("bili_daily_draft_limit_reached")
        payload: dict[str, Any] = {
            "text": cleaned,
            "source": clean_text(source)[:32] or "patrol",
            "topic_hint": clean_text(topic_hint)[:100],
            "source_ref": clean_text(source_ref)[:80],
        }
        if images:
            payload["images"] = [dict(img) for img in images[:4] if isinstance(img, dict)]
        res = await self.client.bili_draft_create(payload)
        self.draft_dates.insert(0, {"day": day, "created": self.clock()})
        await self._save_draft_dates()
        return res

    async def poll_inbox(self) -> dict[str, Any]:
        """Poll Owner-only Bilibili DM video shares and optional read-only inbox digest."""
        self._ensure_current()
        cfg = self.policy
        owner_dm_videos = 0
        inbox_counts: dict[str, int] = {"reply": 0, "at": 0, "like": 0}
        summary_parts: list[str] = []

        if not cfg.enable_owner_dm_watch and not cfg.enable_inbox_digest:
            return {
                "ok": True,
                "owner_dm_videos": 0,
                "inbox_counts": inbox_counts,
                "summary": "未开启 Owner 私信投喂或消息摘要",
            }
        if not self.creds.get("sessdata"):
            raise BiliClientError("bili_credentials_missing")

        # 1. Owner-only DM video shares (STRICT talker_id & sender_uid == owner_bili_uid)
        if cfg.enable_owner_dm_watch and cfg.owner_bili_uid:
            uid = cfg.owner_bili_uid
            if MID_RE.fullmatch(uid):
                last_seq = (
                    int(self.dm_cursor.get("last_seqno") or 0)
                    if str(self.dm_cursor.get("owner_bili_uid") or "") == uid
                    else 0
                )
                dm_data = await self._request(
                    VC_FETCH_MSGS_PATH,
                    {
                        "talker_id": uid,
                        "session_type": 1,
                        "begin_seqno": last_seq,
                        "size": 20,
                    },
                    origin="vc",
                )
                max_seq, items = parse_owner_dm_messages(
                    dm_data, owner_bili_uid=uid, min_seqno=last_seq
                )
                emitted_seq = last_seq
                batch = items[:3]
                for item in batch:
                    bvid = item.get("bvid")
                    short_url = item.get("short_url")
                    if not bvid and short_url and self.public_client is not None:
                        try:
                            bvid = await self.public_client.resolve_short(short_url)
                        except Exception:
                            bvid = None
                    if not bvid:
                        emitted_seq = max(emitted_seq, int(item["seqno"]))
                        continue
                    emit_fn = getattr(self.client, "bili_owner_dm_video", None)
                    if callable(emit_fn):
                        await emit_fn(
                            {
                                "bvid": bvid,
                                "page": int(item.get("page") or 1),
                                "title": str(item.get("title") or "")[:120],
                                "seqno": str(item["seqno"]),
                                "sender_uid": uid,
                            }
                        )
                    owner_dm_videos += 1
                    emitted_seq = max(emitted_seq, int(item["seqno"]))

                new_cursor = emitted_seq if len(items) > 3 else max_seq
                if new_cursor != last_seq or self.dm_cursor.get("owner_bili_uid") != uid:
                    self.dm_cursor = {"owner_bili_uid": uid, "last_seqno": new_cursor}
                    await self._save_dm_cursor()
                if owner_dm_videos:
                    summary_parts.append(f"收到 Owner 分享视频 {owner_dm_videos} 条")

        # 2. Optional read-only Inbox digest (/x/msgfeed/{reply,at,like})
        if cfg.enable_inbox_digest:
            cursor_changed = False
            excerpts: list[str] = []
            for kind, path in (
                ("reply", MSGFEED_REPLY_PATH),
                ("at", MSGFEED_AT_PATH),
                ("like", MSGFEED_LIKE_PATH),
            ):
                cur_key = f"{kind}_ts"
                since_ts = float(self.inbox_cursors.get(cur_key, 0.0))
                try:
                    feed_data = await self._request(path)
                except BiliClientError as exc:
                    if exc.code not in ACCOUNT_UNAVAILABLE_ERRORS:
                        raise
                    continue
                new_ts, parsed = parse_inbox_notifications(
                    kind, feed_data, since_ts=since_ts, limit=10
                )
                inbox_counts[kind] = len(parsed)
                if new_ts > since_ts:
                    self.inbox_cursors[cur_key] = new_ts
                    cursor_changed = True
                for entry in parsed[:2]:
                    label = {"reply": "回复", "at": "@提及", "like": "点赞"}[kind]
                    snippet = entry.get("excerpt") or entry.get("title") or ""
                    if snippet:
                        excerpts.append(f"[{label}] {snippet[:60]}")
            if cursor_changed:
                await self._save_inbox_cursors()
            total_inbox = sum(inbox_counts.values())
            if total_inbox:
                summary_parts.append(
                    f"新消息: 回复 {inbox_counts['reply']}"
                    f" / @ {inbox_counts['at']} / 赞 {inbox_counts['like']}"
                )
                if excerpts:
                    summary_parts.append("；".join(excerpts[:4]))

        raw_summary = "；".join(summary_parts) if summary_parts else "暂无新的私信投喂或消息"
        try:
            safe_summary = _sanitize_summary(raw_summary, self._secrets(), limit=400)
        except BiliClientError:
            safe_summary = f"私信视频 {owner_dm_videos} 条，消息 {sum(inbox_counts.values())} 条"
        return {
            "ok": True,
            "owner_dm_videos": owner_dm_videos,
            "inbox_counts": inbox_counts,
            "summary": safe_summary,
        }

    async def _finish_interaction_action(
        self, token: Any, bvid: str, kind: str, status: str
    ) -> None:
        token["status"] = status
        await self._save_actions_log()
        if status != "done":
            return
        if not re.fullmatch(BVID, bvid):
            return
        idx_item = self.watched_index.get("items", {}).get(bvid)
        if idx_item is not None:
            acts = list(idx_item.get("actions") or [])
            if kind not in acts:
                acts.append(kind)
                idx_item["actions"] = sorted(acts)
            await self._save_watched_index()
        doc = self._watched_cache.get(bvid)
        if doc is None:
            doc = await self.client.state_get(f"watched.{bvid}")
        if isinstance(doc, dict):
            doc_acts = list(doc.get("actions") or [])
            if kind not in doc_acts:
                doc_acts.append(kind)
                doc["actions"] = sorted(doc_acts)
            self._watched_cache[bvid] = doc
            await self.client.state_set(f"watched.{bvid}", doc)

    def _actions_by_bvid(self, bvids: list[str]) -> dict[str, list[str]]:
        wanted = set(bvids)
        grouped: dict[str, set[str]] = {}
        for act in self.actions_log:
            if act.get("status") == "done" and act.get("bvid") in wanted and act.get("kind"):
                grouped.setdefault(str(act["bvid"]), set()).add(str(act["kind"]))
        items = self.watched_index.get("items", {})
        for bv in bvids:
            for kind in (items.get(bv) or {}).get("actions") or []:
                grouped.setdefault(bv, set()).add(str(kind))
        return {k: sorted(v) for k, v in grouped.items()}

    async def recent_surfed(
        self,
        limit: int = 4,
        max_age: float = 172800.0,
        now: float | None = None,
        session_scope: str = "",
    ) -> list[dict[str, Any]]:
        """Return up to `limit` recently watched patrol notes visible to `session_scope`."""
        current = self.clock() if now is None else float(now)
        scope = str(session_scope or "").strip()
        items = self.watched_index.get("items", {})
        eligible: list[tuple[str, dict[str, Any], bool]] = []
        for bv, item in items.items():
            if (
                item.get("status") != "done"
                or not item.get("has_summary", True)
                or float(item.get("created") or 0.0) < current - max_age
            ):
                continue
            visible, is_prio = _private_priority_visible(item, session_scope=scope, now=current)
            if not visible:
                continue
            eligible.append((bv, item, is_prio))
        eligible.sort(
            key=lambda triple: (1 if triple[2] else 0, float(triple[1].get("created") or 0.0)),
            reverse=True,
        )
        max_items = max(1, int(limit))
        actions_map = self._actions_by_bvid([bv for bv, _, _ in eligible[: max_items * 2]])

        results: list[dict[str, Any]] = []
        for bv, item, _ in eligible:
            if len(results) >= max_items:
                break
            doc = self._watched_cache.get(bv)
            if doc is None and self.client is not None:
                raw_doc = await self.client.state_get(f"watched.{bv}")
                if isinstance(raw_doc, dict):
                    doc = raw_doc
                    self._watched_cache[bv] = doc
            if not isinstance(doc, dict):
                continue
            doc_visible, _ = _private_priority_visible(doc, session_scope=scope, now=current)
            if not doc_visible:
                continue
            raw_summary = str(doc.get("summary") or "")
            if not raw_summary:
                continue
            notes = _truncate_text(raw_summary, 220)
            if not notes:
                continue
            created = float(doc.get("created") or item.get("created") or 0.0)
            doc_acts = [str(a) for a in (doc.get("actions") or [])]
            acts = sorted(set([*doc_acts, *actions_map.get(bv, [])]))
            results.append(format_surfed_entry(bv, created, notes, acts, self.zone))
        return results

    async def lookup_watched(
        self, bvid: str, limit: int = 360, session_scope: str = ""
    ) -> dict[str, Any] | None:
        """Look up prior patrol notes and actions for one BV ID visible to `session_scope`."""
        if not isinstance(bvid, str) or not re.fullmatch(BVID, bvid):
            return None
        scope = str(session_scope or "").strip()
        now = self.clock()
        item = self.watched_index.get("items", {}).get(bvid)
        if item is not None:
            if item.get("status") != "done" or not item.get("has_summary", True):
                return None
            item_visible, _ = _private_priority_visible(item, session_scope=scope, now=now)
            if not item_visible:
                return None

        doc = self._watched_cache.get(bvid)
        if doc is None and self.client is not None:
            raw_doc = await self.client.state_get(f"watched.{bvid}")
            if isinstance(raw_doc, dict):
                doc = raw_doc
                self._watched_cache[bvid] = doc
        if not isinstance(doc, dict):
            return None
        doc_visible, _ = _private_priority_visible(doc, session_scope=scope, now=now)
        if not doc_visible:
            return None
        raw_summary = str(doc.get("summary") or "")
        if not raw_summary:
            return None

        created = float(doc.get("created") or (item.get("created") if item else 0.0) or 0.0)
        actions = self._actions_by_bvid([bvid]).get(bvid, [])
        doc_actions = [str(a) for a in (doc.get("actions") or [])]
        merged_actions = sorted(set([*actions, *doc_actions]))
        notes = _truncate_text(raw_summary, min(1200, max(1, int(limit))))
        if not notes:
            return None
        return format_watched_lookup(created, notes, merged_actions, self.zone)

    def _history_counts(self) -> dict[str, int]:
        done = 0
        processing = 0
        retryable = 0
        uncertain = 0
        exhausted = 0
        for item in self.watched_index.get("items", {}).values():
            st = item.get("status")
            if st == "done" and item.get("has_summary", True):
                done += 1
            elif st in {"reading", "analyzing"}:
                processing += 1
            elif st == "retryable":
                retryable += 1
                if int(item.get("attempts") or 0) >= MAX_READ_ATTEMPTS:
                    exhausted += 1
            elif st in {"uncertain", "attempted"} or (
                st == "done" and not item.get("has_summary", True)
            ):
                uncertain += 1
        return {
            "done": done,
            "processing": processing,
            "retryable": retryable,
            "uncertain": uncertain,
            "exhausted": exhausted,
        }

    async def status(self) -> dict[str, Any]:
        """Return sanitized admin status matching built-in BiliWatcher.status()."""
        day = self.local().date().isoformat()
        runs = sorted(
            self.recent_runs,
            key=lambda r: float(r.get("created") or 0.0),
            reverse=True,
        )[:10]
        buvid4_status = (
            str(self.buvid4_device.get("status") or "not_attempted")
            if self.buvid4_device
            else "not_attempted"
        )
        return build_account_status(
            policy=self.policy,
            overridden=self.overridden,
            env_policy=self.env_policy,
            creds=self.creds,
            creds_source=self.creds_source,
            buvid4_status=buvid4_status,
            buvid4_attempted_at=self.buvid4_device.get("attempted_at")
            if self.buvid4_device
            else None,
            account=self.account,
            checked_at=self.checked_at,
            cooldown_until=self.blocked_until,
            last_error=self.last_error,
            recent_runs=runs,
            actions_today=self._actions_for_day(day),
            watched_counts=self._history_counts(),
            uncertain_actions=sum(
                1 for act in self.actions_log if act.get("status") == "uncertain"
            ),
            timezone=self.timezone,
            has_refresh_token=bool(self.refresh_token),
            refresh_status=self.refresh_status,
            last_refresh_check_at=self.last_refresh_check_at,
            last_refreshed_at=self.last_refreshed_at,
            coin_balance=self._get_coin_balance(),
            auto_followed_count=sum(
                1 for item in self.followed_ups if item.get("status") == "active"
            ),
            owner_dm_cursor=int(self.dm_cursor.get("last_seqno") or 0),
        )

    async def _claim_bvid(self, bvid: str, run_id: str, now: float) -> bool:
        async with self.state_lock:
            items = self.watched_index.setdefault("items", {})
            existing = items.get(bvid)
            if existing is None:
                items[bvid] = {
                    "status": "reading",
                    "run_id": run_id,
                    "created": now,
                    "attempts": 1,
                    "retry_after": None,
                    "actions": [],
                    "has_summary": False,
                }
                await self._save_watched_index()
                return True

            retry_after = existing.get("retry_after")
            attempts = int(existing.get("attempts") or 0)
            if (
                existing.get("status") == "retryable"
                and retry_after is not None
                and float(retry_after) <= now
                and attempts < MAX_READ_ATTEMPTS
            ):
                existing["run_id"] = run_id
                existing["status"] = "reading"
                existing["created"] = now
                existing["attempts"] = attempts + 1
                existing["retry_after"] = None
                await self._save_watched_index()
                return True
            return False

    async def _start_analysis(self, bvid: str, run_id: str) -> bool:
        async with self.state_lock:
            item = self.watched_index.get("items", {}).get(bvid)
            if item and item.get("run_id") == run_id and item.get("status") == "reading":
                item["status"] = "analyzing"
                await self._save_watched_index()
                return True
            return False

    async def _recover_run(self, run_id: str) -> None:
        async with self.state_lock:
            now = self.clock()
            changed = False
            for item in self.watched_index.get("items", {}).values():
                if item.get("run_id") != run_id:
                    continue
                st = item.get("status")
                if st == "reading":
                    attempts = int(item.get("attempts") or 0)
                    item["status"] = "retryable" if attempts > 0 else "uncertain"
                    item["retry_after"] = (
                        max(now + READ_RETRY_SECONDS, self.blocked_until)
                        if attempts > 0 and attempts < MAX_READ_ATTEMPTS
                        else None
                    )
                    changed = True
                elif st == "analyzing":
                    item["status"] = "uncertain"
                    changed = True
            if changed:
                await self._save_watched_index()

    async def _finish(
        self, run_id: str, status: str, completed: int, reason: str | None = None
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"status": status, "learned": completed, "reason": reason}
        for run in self.recent_runs:
            if run.get("id") == run_id:
                run["status"] = status
                run["reason"] = reason
                break
        await self._save_recent_runs()
        if status == "failed":
            items = self.watched_index.get("items", {})
            run_items = [(bv, item) for bv, item in items.items() if item.get("run_id") == run_id]
            learned = sum(
                1
                for _, item in run_items
                if item.get("status") == "done" and item.get("has_summary", True)
            )
            result["learned"] = learned
            run_bvids = {bv for bv, _ in run_items}
            has_uncertain = any(item.get("status") == "uncertain" for _, item in run_items) or any(
                act.get("bvid") in run_bvids and act.get("status") == "uncertain"
                for act in self.actions_log
            )
            if has_uncertain:
                result["requires_review"] = True
        return result

    async def _check_patrol_budget(self) -> None:
        budget = await self.client.ai_budget_check("patrol")
        if budget.get("hard_stop"):
            raise BiliClientError("budget_hard_stop")
        if not budget.get("available", True):
            raise BiliClientError("budget_exhausted")

    async def _patrol_exchange(self, candidates=None) -> dict:
        exchange = getattr(self.client, "bili_patrol_exchange", None)
        if not self.supports_patrol_exchange or not callable(exchange):
            return {}
        self._ensure_current()
        try:
            result = await exchange(candidates)
        except PluginRpcError as exc:
            if exc.code in {"plugin_unknown_method", "plugin_unknown_frame"}:
                return {}
            # A timed-out offer may already be durable. Poll before using a paid fallback.
            if candidates is None or exc.code in RISK_CODES:
                raise
            result = await exchange()
        self._ensure_current()
        if not isinstance(result, dict):
            return {}
        if finished := result.get("completed"):
            async with self.state_lock:
                items = self.watched_index.setdefault("items", {})
                for bv, entry in finished.items():
                    items.setdefault(bv, entry)
                await self._save_watched_index()
        return result

    async def _public_patrol_batch(self, candidates: list[dict]) -> list[dict]:
        batch = []
        token = self.public_read_context.set((self.credentials_epoch, None))
        try:
            for candidate in candidates[:8]:
                self._ensure_current()
                bv = candidate["bvid"]
                try:
                    _, mat = await self.material(bv, lightweight=True)
                except BiliClientError as exc:
                    if (
                        exc.code not in PUBLIC_DEGRADE_ERRORS
                        and exc.code != "bili_restricted_material"
                    ):
                        raise
                    continue
                # Do not forward raw material, personalized preferences, URLs or identifiers.
                fields = {
                    "bvid": bv,
                    "title": mat.get("title") or candidate.get("title"),
                    "author": mat.get("up_name") or candidate.get("up"),
                    "duration_sec": mat.get("duration"),
                    "desc": mat.get("description"),
                    "tags": candidate.get("tags") or mat.get("tags") or [candidate.get("category")],
                    "pubdate": mat.get("pubdate"),
                    "subtitle_excerpt": mat.get("subtitle_excerpt"),
                    "hot_comments": mat.get("hot_comments_unverified"),
                    "danmaku": (mat.get("danmaku_highlights") or {}).get("top_danmaku"),
                }
                raw = json.dumps(fields, ensure_ascii=False)
                if not any(len(s) >= 6 and s in raw for s in self._secrets()):
                    batch.append(public_patrol_candidate(fields))
        finally:
            self.public_read_context.reset(token)
        return batch

    async def _patrol_selection(self) -> tuple[Selection | None, dict | None, bool, str | None]:
        handoff = await self._patrol_exchange()
        if native := handoff.get("native"):
            picks = [Pick(bvid=bv) for bv in native[:2]]
            return Selection(selected=picks), None, True, "automation_native"
        fallback = handoff.get("fallback")
        if handoff.get("waiting") and not fallback:
            return Selection(selected=[]), None, False, "automation_waiting"
        candidates = fallback or await self.candidates()
        self._ensure_current()
        if not candidates:
            return None, None, False, None

        prefs: dict[str, Any] = {}
        private_topic: dict[str, Any] | None = None
        fetch_prefs = getattr(self.client, "bili_memory_preferences", None)
        if callable(fetch_prefs):
            try:
                pref_res = await fetch_prefs()
            except PluginRpcError as exc:
                if exc.code not in {"plugin_unknown_method", "plugin_unknown_frame"}:
                    raise
                pref_res = {}
            if isinstance(pref_res, dict):
                raw_prefs = pref_res.get("preferences")
                if isinstance(raw_prefs, dict) and raw_prefs:
                    prefs = dict(raw_prefs)
                raw_priv = pref_res.get("private_topic")
                if (
                    isinstance(raw_priv, dict)
                    and isinstance(raw_priv.get("handle"), str)
                    and raw_priv["handle"].strip()
                ):
                    private_topic = dict(raw_priv)

        if handoff.get("enabled") and not fallback and private_topic is None:
            batch = await self._public_patrol_batch(candidates)
            if batch:
                accepted = await self._patrol_exchange(batch)
                if any(accepted.get(k) for k in ("waiting", "completed", "native")):
                    return Selection(selected=[]), None, False, "automation_delegated"

        raw_payload: dict[str, Any] = {
            "candidates": candidates,
            **({"memory_preferences": prefs} if prefs else {}),
        }
        non_av_dynamics = [
            d for d in getattr(self, "_last_rich_dynamics", []) if d.get("type") != "av"
        ][:5]
        if self.policy.enable_rich_dynamics and non_av_dynamics:
            raw_payload["rich_dynamics"] = non_av_dynamics
        if self.policy.allow_coin or self.policy.allow_follow:
            raw_payload["interaction_hints"] = {
                "allow_coin": bool(self.policy.allow_coin),
                "allow_follow": bool(self.policy.allow_follow),
            }
        payload = self._bounded(raw_payload)
        if "memory_preferences" not in payload:
            private_topic = None
        self._ensure_current()
        screen_res = await self.client.ai_screen(payload, budget_lane="patrol", purpose="source")
        if screen_res.get("passed") is False:
            raise BiliClientError("ai_screen_rejected")
        self._ensure_current()
        raw = await self.client.ai_generate("bili_selection", payload, budget_lane="patrol")
        self._ensure_current()
        selection = parse_patrol_selection(
            raw, {v["bvid"] for v in candidates}, error_cls=BiliClientError
        )
        return selection, private_topic, False, None

    async def run_once(self, *, slot: str | None = None) -> dict[str, Any]:
        """Run one full autonomous patrol round with selection, reading, analysis, and events."""
        if not self._is_module_enabled():
            raise BiliClientError("module_disabled")
        key = uuid.uuid4().hex
        return await self._run_once(slot, key)

    async def _run_once(self, slot: str | None, key: str) -> dict[str, Any]:
        if self.run_lock.locked():
            return {"status": "busy"}
        async with self.run_lock:
            await self._ensure_patrol_preflight()

            day = self.local().date().isoformat()
            effective_slot = slot or ("manual-" + key)
            if any(
                r.get("day") == day and r.get("slot") == effective_slot for r in self.recent_runs
            ):
                return {"status": "already_attempted"}

            self.recent_runs.insert(
                0,
                {
                    "id": key,
                    "day": day,
                    "slot": effective_slot,
                    "status": "working",
                    "created": self.clock(),
                    "reason": None,
                },
            )
            await self._save_recent_runs()
            await self._push_runtime_status(current_activity="bili_patrol")

            reason: str | None = None
            outcome = None
            completed = 0
            token = self.patrol_context.set((self.policy_epoch, self.credentials_epoch))
            try:
                if self.refresh_token:
                    try:
                        refresh_res = await self.maybe_refresh_cookie(force=False)
                        if refresh_res.get("refreshed"):
                            # Refresh rotated credentials cleanly; advance patrol context epoch.
                            self.patrol_context.set((self.policy_epoch, self.credentials_epoch))
                    except BiliClientError as exc:
                        if exc.code in RISK_CODES:
                            raise
                        log.info("event=bili_patrol_autorefresh_skipped reason=%s", exc.code)
                epoch = self.credentials_epoch
                await self.nav()
                selection, private_topic, native, outcome = await self._patrol_selection()
                if selection is None:
                    return await self._finish(key, "empty", 0)

                picks = selection.selected[:2]
                for idx, pick in enumerate(picks):
                    self._ensure_current()
                    if not await self._claim_bvid(pick.bvid, key, self.clock()):
                        continue
                    learning_start = self.clock()
                    if self._client_connected():
                        await self.client.report_activity(
                            kind="bili_reading", active=True, updated_at=learning_start
                        )
                    aid, material = await self.material(pick.bvid)
                    material = self._bounded(material)
                    await self._check_patrol_budget()
                    self._ensure_current()
                    if not await self._start_analysis(pick.bvid, key):
                        raise BiliClientError("bili_watch_claim_lost")

                    res = await self.client.ai_video_analyze(
                        pick.bvid,
                        material,
                        budget_lane="patrol",
                        **({"force_video": True} if native else {}),
                    )
                    raw_summary = str(res.get("text") or "")
                    mode = str(res.get("mode") or "text")
                    scope = str(
                        res.get("material_scope")
                        or material.get("material_scope")
                        or "metadata_only"
                    )
                    stop_for_risk = res.get("reason") == "risk" or self.blocked_until > self.clock()
                    label = learning_source_label(mode, scope)

                    self._ensure_current(epoch=epoch, allow_cooldown=stop_for_risk)
                    if mode == "whisper_queued":
                        async with self.state_lock:
                            item = self.watched_index.get("items", {}).get(pick.bvid)
                            if (
                                item is not None
                                and item.get("run_id") == key
                                and item.get("status") in {"analyzing", "uncertain"}
                            ):
                                item["status"] = "whisper_queued"
                                item["has_summary"] = False
                                await self._save_watched_index()
                        if stop_for_risk:
                            reason = "bili_account_risk"
                            break
                        continue
                    summary = _sanitize_summary(raw_summary, self._secrets(), limit=1000)
                    text = f"{label} · {pick.bvid}\n{summary}"
                    learned_at = self.clock()
                    title_str = str(material.get("title", ""))

                    private_first = False
                    owner_private = False
                    audience = ""
                    private_scope = ""
                    private_expires_at: float | None = None
                    if private_topic is not None:
                        async with self.state_lock:
                            pre_item = self.watched_index.get("items", {}).get(pick.bvid)
                            if (
                                pre_item is None
                                or pre_item.get("run_id") != key
                                or pre_item.get("status") not in {"analyzing", "uncertain"}
                            ):
                                raise BiliClientError("bili_watch_claim_lost")
                        commit_fn = getattr(self.client, "bili_commit_private_topic", None)
                        if not callable(commit_fn):
                            raise BiliClientError("bili_private_request_revoked")
                        commit_res = await commit_fn(str(private_topic["handle"]), pick.bvid)
                        if not isinstance(commit_res, dict) or not commit_res.get("committed"):
                            raise BiliClientError("bili_private_request_revoked")
                        owner_private = bool(commit_res.get("owner_private", False))
                        audience = str(commit_res.get("audience") or "").strip()
                        private_scope = str(commit_res.get("session_scope") or "").strip()
                        if not audience or not private_scope:
                            raise BiliClientError("bili_private_request_revoked")
                        private_first = True
                        private_expires_at = learned_at + PRIVATE_SHARE_PRIORITY_SECONDS
                        share_owner = owner_private
                    else:
                        share_owner = bool(pick.share_owner and not pick.private_topic_ref)

                    async with self.state_lock:
                        item = self.watched_index.get("items", {}).get(pick.bvid)
                        if (
                            item is None
                            or item.get("run_id") != key
                            or item.get("status") not in {"analyzing", "uncertain"}
                        ):
                            raise BiliClientError("bili_watch_claim_lost")
                        existing_actions = list(item.get("actions") or [])
                        doc: dict[str, Any] = {
                            "bvid": pick.bvid,
                            "created": learned_at,
                            "summary": text,
                            "actions": existing_actions,
                        }
                        if private_first and private_expires_at is not None:
                            doc["private_scope"] = private_scope
                            doc["private_expires_at"] = private_expires_at
                            item["private_scope"] = private_scope
                            item["private_expires_at"] = private_expires_at
                        else:
                            item.pop("private_scope", None)
                            item.pop("private_expires_at", None)
                        self._watched_cache[pick.bvid] = doc
                        await self.client.state_set(f"watched.{pick.bvid}", doc)
                        item["status"] = "done"
                        item["created"] = learned_at
                        item["has_summary"] = True
                        await self._save_watched_index()

                    event_payload = build_watched_event_payload(
                        bvid=pick.bvid,
                        learning_seconds=learned_at - learning_start,
                        private_first=private_first,
                        owner_private=owner_private,
                        audience=audience,
                        title=title_str,
                        summary=summary,
                    )
                    if private_first:
                        report_text: str | None = text if owner_private else None
                        mood_nick: str | None = None
                    else:
                        report_text = text
                        mood_nick = (
                            selection.mood_longnick.strip()
                            if idx == len(picks) - 1
                            and not stop_for_risk
                            and selection.mood_longnick.strip()
                            else None
                        )
                    if self._client_connected():
                        await self.client.emit_world_event(
                            "bili_video_watched",
                            event_payload,
                            importance="high" if share_owner else "normal",
                            business_key=pick.bvid,
                            report_text=report_text,
                            mood_longnick=mood_nick,
                        )
                        await self.client.report_activity(
                            kind="bili_reading", active=False, updated_at=self.clock()
                        )
                    completed += 1
                    if stop_for_risk:
                        reason = "bili_account_risk"
                        break
                    if not private_first and not native:
                        await self._interaction(pick.bvid, aid, pick, epoch)
                if not reason and (
                    self.policy.enable_owner_dm_watch or self.policy.enable_inbox_digest
                ):
                    try:
                        await self.poll_inbox()
                    except BiliClientError as exc:
                        if exc.code in RISK_CODES:
                            raise
                        log.info("event=bili_patrol_inbox_poll_skipped reason=%s", exc.code)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.info("event=bili_patrol_inbox_poll_error err=%s", type(exc).__name__)
            except asyncio.CancelledError:
                await self._recover_run(key)
                await self._finish(key, "abandoned", completed, "bili_patrol_cancelled")
                raise
            except Exception as exc:
                await self._recover_run(key)
                if isinstance(exc, PluginRpcError) and re.fullmatch(r"[a-z_0-9]{1,80}", exc.code):
                    reason = exc.code
                else:
                    reason = "bili_patrol_failed"
                if reason not in SILENT_PATROL_FAILURE_REASONS:
                    log.info("event=bili_account_failed reason=%s", reason)
            finally:
                self.patrol_context.reset(token)
                with contextlib.suppress(Exception):
                    if self._client_connected():
                        await self.client.report_activity(
                            kind="bili_reading", active=False, updated_at=self.clock()
                        )
                with contextlib.suppress(Exception):
                    if self._client_connected():
                        await self._push_runtime_status(current_activity=None)

            return await self._finish(
                key, "failed" if reason else "done", completed, reason or outcome
            )
