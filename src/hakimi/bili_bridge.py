"""Kernel bridge proxies for external `bilibili_surf` hot-plug plugin."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import math
import re
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from hakimi_plugin_sdk.bili_common import (
    BVID,
    BVID_RE,
    COVER_URL_RE,
    CREDENTIAL_KEYS,
    MAX_COVER_THUMB_BYTES,
    MID_RE,
    PUBLIC_DEGRADE_ERRORS,
    RANKING_ALLOWED_RIDS,
    RISK_CODES,
    RISK_COOLDOWN_SECONDS,
    BiliPolicy,
    validate_cookie,
)

from .bot_server import is_persona_owner
from .budget_policy import PATROL_LANE
from .models import Message, Video
from .output_links import filter_reply_links
from .plugin_bus import (
    _MAX_KV_VALUE_BYTES,
    DomainFrameSpec,
    DomainHook,
    RemoteModuleProxy,
    StateFallbackOutcome,
    StateFallbackProvider,
    _sanitize_payload,
    _scrub_json_secrets,
    ensure_plugin_kv_state_table,
    register_default_domain_hook,
)
from .roaming_logger import redact_public_summary
from .security import (
    Rejected,
    clean_text,
    configured_secrets,
    safe_output,
    set_runtime_secret_bucket,
)
from .social import owner_target, permits_chat_export
from .sqlite_ddl import exec_ddl_statements
from .work_usage import model_work
from .world_state import private_event_audience

log = logging.getLogger("hakimi")

_BILI_PRIVATE_SHARE_PRIORITY_SECONDS = 24 * 3600
_BILI_PRIVATE_HANDLE_TTL_SECONDS = 1800.0
_BILI_PRIVATE_HANDLE_MAX_COMMITS = 2
_MAX_BILI_PRIVATE_HANDLES = 64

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


_RISK_CODES = RISK_CODES
_RPC_TRANSPORT_ERRORS = frozenset({"plugin_disconnected", "plugin_rpc_timeout"})
_PUBLIC_DEGRADE_ERRORS = (
    PUBLIC_DEGRADE_ERRORS | _RPC_TRANSPORT_ERRORS | frozenset({"bilibili_unavailable"})
)
_REVOCATION_ERRORS = frozenset(
    {
        "module_disabled",
        "bili_settings_changed",
        "bili_request_revoked",
        "video_watch_invalidated",
    }
)
_validate_cookie_str = validate_cookie
BILI_BROWSE_KINDS = frozenset({"toview", "favorites", "history", "live_following", "rich_dynamics"})
BILI_SEARCH_TYPES = frozenset({"video", "bili_user"})
_MAX_OWNER_DM_SEEN = 256
_OWNER_DM_SEEN_TTL_SECONDS = 3600.0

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


def _secret_str(raw: Any) -> str:
    return raw.get_secret_value() if hasattr(raw, "get_secret_value") else str(raw or "")


def _to_video(raw: Any, *, expected_bvid: str | None = None) -> Video:
    if not isinstance(raw, dict):
        raise Rejected("bilibili_schema_changed")
    try:
        bv = str(raw["bvid"])
        if expected_bvid is not None and bv != expected_bvid:
            raise ValueError("bvid_mismatch")
        raw_pub = raw.get("published_at", 0)
        if isinstance(raw_pub, bool):
            raise ValueError("invalid_published_at")
        return Video(
            bvid=bv,
            mid=str(raw["mid"]),
            title=clean_text(str(raw["title"]))[:200],
            description=clean_text(str(raw.get("description", "")))[:2000],
            author=clean_text(str(raw["author"]))[:100],
            published_at=int(raw_pub),
        )
    except (KeyError, TypeError, ValueError, ValidationError):
        raise Rejected("bilibili_schema_changed") from None


def _env_policy_dict(settings: Any) -> dict[str, Any]:
    return BiliPolicy(
        enabled=bool(getattr(settings, "bili_autonomous_enabled", False))
    ).model_dump()


def _clean_policy_dict(raw: dict[str, Any], env_policy: dict[str, Any]) -> dict[str, Any]:
    merged = dict(env_policy)
    if isinstance(raw, dict):
        for key in BiliPolicy.model_fields:
            if key in raw:
                merged[key] = raw[key]
    try:
        return BiliPolicy.model_validate(merged).model_dump()
    except ValidationError:
        return BiliPolicy.model_validate(env_policy).model_dump()


def _normalize_follow_items(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw[:200]:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("mid") or "").strip()
        if not MID_RE.fullmatch(mid):
            continue
        ts = _finite_float(entry.get("followed_at"))
        out.append(
            {
                "mid": mid,
                "uname": clean_text(str(entry.get("uname") or ""))[:80],
                "reason": clean_text(str(entry.get("reason") or ""))[:160],
                "source_bvid": str(entry.get("source_bvid") or "")[:32],
                "followed_at": ts if ts is not None else 0.0,
                "status": str(entry.get("status") or "followed")[:32],
            }
        )
    return out


def _is_active_follow(entry: dict[str, Any]) -> bool:
    return str(entry.get("status") or "followed") != "unfollowed"


def _coin_balance_from_account(account_state: dict[str, Any]) -> float | int | None:
    raw_bal = account_state.get("coin_balance")
    if raw_bal is None and isinstance(account_state.get("account"), dict):
        acc = account_state["account"]
        raw_bal = acc.get("coin_balance")
        if raw_bal is None:
            raw_bal = acc.get("money")
    if isinstance(raw_bal, bool) or raw_bal is None:
        return None
    if isinstance(raw_bal, int):
        return raw_bal
    if isinstance(raw_bal, float) and math.isfinite(raw_bal):
        return raw_bal
    return None


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def _private_priority_visible(
    meta: dict[str, Any] | None, *, session_scope: str, now: float
) -> tuple[bool, bool]:
    if not isinstance(meta, dict):
        return True, False
    p_scope = str(meta.get("private_scope") or "")
    exp = _finite_float(meta.get("private_expires_at")) or 0.0
    if p_scope and exp > now:
        if session_scope and session_scope == p_scope:
            return True, True
        return False, False
    return True, False


class RemoteBiliClient:
    """Kernel-side proxy delegating public Bilibili lookups to external `bilibili_surf`."""

    def __init__(self, service: Any) -> None:
        self.svc = service
        self.s = service.s
        self.last_request: float = 0.0
        self.blocked_until: float = 0.0

    def _resolve_proxy(self) -> RemoteModuleProxy:
        mod = self.svc.modules.get("bilibili_surf")
        if mod is not None and not getattr(mod, "enabled", True):
            raise Rejected("module_disabled")
        if not getattr(self.svc.s, "bilibili_enabled", True):
            raise Rejected("bilibili_disabled")
        if not isinstance(mod, RemoteModuleProxy) or not mod._session.ready or mod._session.closed:
            raise Rejected("bilibili_unavailable")
        return mod

    async def _call_rpc(
        self, method: str, params: dict[str, Any], *, rpc_timeout: float = 15.0
    ) -> Any:
        proxy = self._resolve_proxy()
        try:
            return await proxy.call_raw_rpc(method, params, timeout=rpc_timeout)
        except Rejected as exc:
            if str(exc) in _RPC_TRANSPORT_ERRORS:
                raise Rejected("bilibili_unavailable") from None
            raise

    async def resolve_short(self, url: str) -> str | None:
        self._resolve_proxy()
        if not isinstance(url, str) or not url.strip():
            raise Rejected("invalid_bilibili_short_link")
        res = await self._call_rpc("bili.resolve_short", {"url": url})
        if res is None:
            return None
        if isinstance(res, dict):
            raw_bvid = res.get("bvid")
        elif isinstance(res, str):
            raw_bvid = res
        else:
            raise Rejected("bilibili_short_link_unavailable")
        if raw_bvid is None or raw_bvid == "":
            return None
        if not isinstance(raw_bvid, str) or not BVID_RE.fullmatch(raw_bvid):
            raise Rejected("bilibili_short_link_target_forbidden")
        return raw_bvid

    async def video(self, bvid: str) -> Video:
        if not isinstance(bvid, str) or not BVID_RE.fullmatch(bvid):
            raise Rejected("invalid_bvid")
        res = await self._call_rpc("bili.video", {"bvid": bvid})
        return _to_video(res, expected_bvid=bvid)

    async def updates(self, mid: str) -> list[Video]:
        if not isinstance(mid, str) or not MID_RE.fullmatch(mid):
            raise Rejected("invalid_mid")
        res = await self._call_rpc("bili.updates", {"mid": mid})
        if not isinstance(res, dict) or not isinstance(res.get("videos"), list):
            raise Rejected("bilibili_schema_changed")
        videos: dict[str, Video] = {}
        for item in res["videos"][:50]:
            video = _to_video(item)
            if video.mid != mid:
                raise Rejected("bilibili_schema_changed")
            videos[video.bvid] = video
        return sorted(videos.values(), key=lambda v: v.published_at, reverse=True)

    async def live_info(self, room_id: str) -> dict[str, Any]:
        if not isinstance(room_id, str) or not MID_RE.fullmatch(room_id):
            raise Rejected("invalid_room_id")
        res = await self._call_rpc("bili.live_info", {"room_id": room_id})
        if not isinstance(res, dict):
            raise Rejected("bilibili_schema_changed")
        status = res.get("live_status")
        if isinstance(status, bool) or status not in {0, 1, 2}:
            raise Rejected("invalid_live_status")
        return {
            "room_id": room_id,
            "live_status": int(status),
            "title": clean_text(str(res.get("title", "")))[:120],
            "area": clean_text(str(res.get("area", "")))[:40],
        }

    async def live_status(self, room_id: str) -> int:
        return int((await self.live_info(room_id))["live_status"])


class RemoteBiliWatcher:
    """Kernel-side proxy for Bilibili small-account patrol, KV credentials, and admin RPCs."""

    def __init__(self, service: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.svc = service
        self.s = service.s
        self.store = service.store
        self.clock = clock
        self.zone = ZoneInfo(getattr(self.s, "bot_timezone", "Asia/Shanghai"))
        self.credentials_epoch: int = 0
        self.policy_epoch: int = 0
        self.blocked_until: float = 0.0
        self.last_request: float = 0.0
        self._cred_update_seq: int = 0
        self._cred_lock = asyncio.Lock()

    def _proxy(self) -> RemoteModuleProxy | None:
        mod = self.svc.modules.get("bilibili_surf")
        return mod if isinstance(mod, RemoteModuleProxy) else None

    def _online_proxy(self) -> RemoteModuleProxy | None:
        proxy = self._proxy()
        if proxy is not None and proxy._session.ready and not proxy._session.closed:
            return proxy
        return None

    def _require_online_proxy(
        self,
        *,
        check_enabled: bool = False,
        unavailable_code: str = "bilibili_module_unavailable",
    ) -> RemoteModuleProxy:
        proxy = self._proxy()
        if check_enabled and proxy is not None and not proxy.enabled:
            raise Rejected("module_disabled")
        if proxy is None or not proxy._session.ready or proxy._session.closed:
            raise Rejected(unavailable_code)
        if check_enabled and not proxy.enabled:
            raise Rejected("module_disabled")
        return proxy

    def _all_secrets(self) -> list[str]:
        svc_secrets = getattr(self.svc, "secrets", None)
        base = list(svc_secrets) if isinstance(svc_secrets, list) else []
        for item in configured_secrets(self.s):
            if item and item not in base:
                base.append(item)
        return base

    def _protect_secrets(self, creds: dict[str, str], *, refresh_token: str = "") -> None:
        cookie_vals = [
            str(creds.get(k) or "")
            for k in CREDENTIAL_KEYS
            if isinstance(creds.get(k), str) and creds.get(k)
        ]
        if isinstance(refresh_token, str) and refresh_token:
            cookie_vals.append(refresh_token)
        elif isinstance(creds.get("refresh_token"), str) and creds.get("refresh_token"):
            cookie_vals.append(str(creds["refresh_token"]))
        set_runtime_secret_bucket(self.s, "bilibili", cookie_vals)
        refresh = getattr(self.svc, "refresh_secrets", None)
        if callable(refresh):
            refresh()
            return
        svc_secrets = getattr(self.svc, "secrets", None)
        if isinstance(svc_secrets, list):
            for val in cookie_vals:
                if val not in svc_secrets:
                    svc_secrets.append(val)

    async def _table_exists(self, table_name: str) -> bool:
        row = await self.store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        return row is not None

    async def _kv_get(self, state_key: str) -> Any | None:
        async with self.store.lock:
            if not await self._table_exists("plugin_kv_state"):
                return None
            row = await self.store.one(
                "SELECT payload FROM plugin_kv_state WHERE plugin_id=? AND state_key=?",
                ("bilibili_surf", state_key),
            )
        if row is None:
            return None
        try:
            return self.store.vault.open(f"plugin-kv:bilibili_surf:{state_key}", row[0])
        except Exception:
            return None

    async def _kv_set(self, state_key: str, value: Any) -> None:
        blob = self.store.vault.seal(f"plugin-kv:bilibili_surf:{state_key}", value)
        now = self.clock()
        async with self.store.transaction():
            await ensure_plugin_kv_state_table(self.store.db)
            await self.store.db.execute(
                "INSERT INTO plugin_kv_state(plugin_id, state_key, payload, updated) "
                "VALUES (?,?,?,?) "
                "ON CONFLICT(plugin_id, state_key) DO UPDATE SET "
                "payload=excluded.payload, updated=excluded.updated",
                ("bilibili_surf", state_key, blob, now),
            )

    async def _load_credentials_from_store(self) -> tuple[dict[str, str], str]:
        kv_creds = await self._kv_get("credentials")
        if isinstance(kv_creds, dict):
            creds_obj = (
                kv_creds.get("creds") if isinstance(kv_creds.get("creds"), dict) else kv_creds
            )
            creds: dict[str, str] = {}
            for key in CREDENTIAL_KEYS:
                raw_val = str(creds_obj.get(key) or "")
                try:
                    creds[key] = _validate_cookie_str(raw_val)
                except ValueError:
                    creds[key] = ""
            return creds, str(kv_creds.get("source") or "sqlite")

        async with self.store.lock:
            has_legacy = await self._table_exists("bili_credentials")
            row = (
                await self.store.one("SELECT payload FROM bili_credentials WHERE id=1")
                if has_legacy
                else None
            )
        if row is not None:
            try:
                saved = self.store.vault.open("bili-credentials", row[0])
            except Exception:
                saved = None
            if isinstance(saved, dict):
                creds = {}
                for key in CREDENTIAL_KEYS:
                    raw_val = str(saved.get(key) or "")
                    try:
                        creds[key] = _validate_cookie_str(raw_val)
                    except ValueError:
                        creds[key] = ""
                return creds, "sqlite"

        env_creds = {
            "sessdata": _secret_str(getattr(self.s, "bili_sessdata", "")),
            "bili_jct": _secret_str(
                getattr(self.s, "bili_bili_jct", getattr(self.s, "bili_jct", ""))
            ),
            "buvid3": _secret_str(getattr(self.s, "bili_buvid3", "")),
            "buvid4": _secret_str(getattr(self.s, "bili_buvid4", "")),
        }
        cleaned_env: dict[str, str] = {}
        for key, raw_val in env_creds.items():
            try:
                cleaned_env[key] = _validate_cookie_str(raw_val)
            except ValueError:
                cleaned_env[key] = ""
        return cleaned_env, "env"

    async def _load_account_state_from_store(self) -> dict[str, Any] | None:
        kv_state = await self._kv_get("account_state")
        if isinstance(kv_state, dict):
            return dict(kv_state)
        async with self.store.lock:
            has_acc = await self._table_exists("bili_account_state")
            has_dev = await self._table_exists("bili_device_state")
            acc_row = (
                await self.store.one(
                    "SELECT blocked_until, last_error, checked_at, account "
                    "FROM bili_account_state WHERE id=1"
                )
                if has_acc
                else None
            )
            dev_row = (
                await self.store.one(
                    "SELECT fingerprint, attempted_at, status FROM bili_device_state WHERE id=1"
                )
                if has_dev
                else None
            )
        if acc_row is None and dev_row is None:
            return None
        opened_account: Any = None
        if acc_row is not None and acc_row["account"] is not None:
            try:
                opened_account = self.store.vault.open("bili-account", acc_row["account"])
            except Exception:
                opened_account = None
        return {
            "blocked_until": float(acc_row["blocked_until"]) if acc_row else 0.0,
            "last_error": acc_row["last_error"] if acc_row else None,
            "checked_at": (
                float(acc_row["checked_at"])
                if acc_row and acc_row["checked_at"] is not None
                else None
            ),
            "account": opened_account,
            "buvid4_device": (
                {
                    "fingerprint": str(dev_row["fingerprint"]),
                    "attempted_at": float(dev_row["attempted_at"]),
                    "status": str(dev_row["status"]),
                }
                if dev_row is not None
                else None
            ),
        }

    async def _sync_cooldown_from_store(self, *, default_risk: bool = False) -> None:
        state = await self._load_account_state_from_store()
        if isinstance(state, dict):
            val = _finite_float(state.get("blocked_until"))
            if val is not None and val > self.blocked_until:
                self.blocked_until = val
        if default_risk and self.blocked_until <= self.clock():
            self.blocked_until = self.clock() + RISK_COOLDOWN_SECONDS

    async def initialize(self) -> None:
        await self._protect_stored_credentials()
        state = await self._load_account_state_from_store()
        if isinstance(state, dict):
            val = _finite_float(state.get("blocked_until"))
            if val is not None and val >= 0.0:
                self.blocked_until = val
        drafts = getattr(self.svc, "bili_drafts", None)
        if drafts is not None and hasattr(drafts, "initialize"):
            await drafts.initialize()

    async def close(self) -> None:
        return None

    async def publish_credentials(self) -> dict[str, str]:
        """Kernel-only credential loader for approved dynamic publishing (never logged/exposed)."""
        await self._sync_cooldown_from_store()
        self._ensure_current()
        creds = await self._protect_stored_credentials()
        return {k: v for k, v in creds.items() if k in CREDENTIAL_KEYS and v}

    async def load_effective_policy(self) -> dict[str, Any]:
        """Load the current validated BiliPolicy dict directly from kernel SQLite/KV."""
        env_policy = _env_policy_dict(self.s)
        kv_policy = await self._kv_get("policy")
        if isinstance(kv_policy, dict):
            cleaned = {k: v for k, v in kv_policy.items() if k not in {"times", "jitter_minutes"}}
            return _clean_policy_dict(cleaned, env_policy)
        async with self.store.lock:
            has_admin = await self._table_exists("admin_config")
            row = (
                await self.store.one("SELECT payload FROM admin_config WHERE key='bili_account'")
                if has_admin
                else None
            )
        if row is not None:
            try:
                saved = self.store.vault.open("admin:bili_account", row[0])
            except Exception:
                saved = None
            if isinstance(saved, dict):
                cleaned = {k: v for k, v in saved.items() if k not in {"times", "jitter_minutes"}}
                return _clean_policy_dict(cleaned, env_policy)
        return env_policy

    def _ensure_current(self, *, epoch: int | None = None, allow_cooldown: bool = False) -> None:
        proxy = self._proxy()
        if proxy is not None and not proxy.enabled:
            raise Rejected("module_disabled")
        if not allow_cooldown and self.blocked_until > self.clock():
            raise Rejected("bili_account_cooling_down")
        if epoch is not None and epoch != self.credentials_epoch:
            raise Rejected("bili_settings_changed")

    async def _check_guard(self, guard: Callable[[], Any] | None) -> None:
        self._ensure_current()
        if guard is not None:
            result = guard()
            if inspect.isawaitable(result):
                result = await result
            if result is False:
                raise Rejected("bili_request_revoked")
        self._ensure_current()

    async def download_credentials(self, guard: Callable[[], Any] | None = None) -> dict[str, str]:
        """Refresh optional `buvid4` via plugin RPC and read decrypted cookies from kernel KV."""
        await self._check_guard(guard)
        async with self._cred_lock:
            await self._check_guard(guard)
            before_creds, _ = await self._load_credentials_from_store()
            epoch_before = self.credentials_epoch
            seq_before = self._cred_update_seq

            proxy = self._online_proxy()
            if proxy is not None and proxy.enabled:
                try:
                    await proxy.call_raw_rpc("bili.ensure_buvid4", {})
                except Rejected as exc:
                    code = str(exc)
                    if code in _RISK_CODES or code == "bili_account_cooling_down":
                        await self._sync_cooldown_from_store(default_risk=(code in _RISK_CODES))
                        raise
                    if code in _REVOCATION_ERRORS:
                        raise

            creds = await self._protect_stored_credentials()

            # `buvid4` SPI autofill updates KV `"credentials"` without rotating account session;
            # keep `credentials_epoch` unchanged so an active VideoWatch download stays valid.
            if (
                self._cred_update_seq == seq_before
                and self.credentials_epoch > epoch_before
                and not before_creds.get("buvid4")
                and bool(creds.get("buvid4"))
                and all(
                    creds.get(k) == before_creds.get(k) for k in ("sessdata", "bili_jct", "buvid3")
                )
            ):
                self.credentials_epoch = epoch_before

            await self._check_guard(guard)
            return dict(creds)

    async def _risk(self, reason: str) -> None:
        safe_reason = reason if reason in _RISK_CODES else "bili_account_risk"
        self.blocked_until = self.clock() + RISK_COOLDOWN_SECONDS
        persisted = False
        proxy = self._online_proxy()
        if proxy is not None:
            try:
                res = await proxy.call_raw_rpc("bili.account.risk", {"reason": safe_reason})
                if isinstance(res, dict):
                    val = _finite_float(res.get("cooldown_until"))
                    if val is not None and val > self.blocked_until:
                        self.blocked_until = val
                persisted = True
            except Exception:
                persisted = False
        if not persisted:
            existing = await self._kv_get("account_state")
            state = dict(existing) if isinstance(existing, dict) else {}
            state["blocked_until"] = self.blocked_until
            state["last_error"] = safe_reason
            await self._kv_set("account_state", state)
        try:
            await self.svc.proactive.alert(
                "bili_account_" + reason,
                "BOISER，小号巡逻遇到凭证过期或平台风控，已暂停 12 小时喵。"
                "请先登录 B 站检查状态，再在后台更新凭证喵。",
            )
        except Exception:
            log.info("event=bili_account_alert_failed")
        raise Rejected(reason)

    async def public_material(
        self,
        video: Video | dict[str, Any] | str,
        guard: Callable[[], Any] | None = None,
        *,
        page: int = 1,
    ) -> dict[str, Any]:
        if isinstance(video, str):
            bvid = video.strip()
            title = ""
            description = ""
            video_payload: dict[str, Any] = {"bvid": bvid, "title": "", "description": ""}
        elif isinstance(video, dict):
            bvid = str(video.get("bvid") or "")
            title = str(video.get("title") or "")
            description = str(video.get("description") or "")
            video_payload = dict(video)
        else:
            bvid = video.bvid
            title = video.title
            description = video.description
            video_payload = video.model_dump(mode="json")

        page_num = (
            page
            if (not isinstance(page, bool) and isinstance(page, int) and 1 <= page <= 999)
            else 1
        )
        fallback: dict[str, Any] = {
            "bvid": bvid,
            "title": clean_text(title)[:150],
            "description": clean_text(description)[:1500],
            "duration": None,
            "subtitle_excerpt": "",
            "subtitle_complete": False,
            "subtitle_status": "unavailable",
            "hot_comments_unverified": [],
            "material_scope": "metadata_only",
        }
        if page_num > 1:
            fallback["page"] = page_num
        await self._check_guard(guard)
        proxy = self._online_proxy()
        if proxy is None:
            await self._check_guard(guard)
            fallback["material_error"] = "bilibili_unavailable"
            return fallback

        try:
            rpc_params: dict[str, Any] = {"video": video_payload, "page": page_num}
            res = await proxy.call_raw_rpc(
                "bili.public_material",
                rpc_params,
                timeout=30.0,
            )
        except Rejected as exc:
            code = str(exc)
            if code in _RISK_CODES or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in _RISK_CODES))
                raise
            if code in _REVOCATION_ERRORS:
                raise
            if code in _PUBLIC_DEGRADE_ERRORS:
                await self._check_guard(guard)
                fallback["material_error"] = code
                return fallback
            raise

        await self._check_guard(guard)
        if not isinstance(res, dict):
            fallback["material_error"] = "bili_public_schema_changed"
            return fallback
        return dict(res)

    async def fetch_cover_thumbnail(self, cover_url: str) -> dict[str, Any] | None:
        """Fetch a bounded JPEG cover thumbnail via external `bilibili_surf` plugin."""
        if (
            not isinstance(cover_url, str)
            or ".." in cover_url
            or not COVER_URL_RE.fullmatch(cover_url)
        ):
            return None
        proxy = self._online_proxy()
        if proxy is None or not proxy.enabled:
            return None
        try:
            res = await proxy.call_raw_rpc("bili.cover_thumb", {"url": cover_url}, timeout=15.0)
        except (Rejected, TimeoutError, ValueError):
            return None
        candidate = res.get("thumbnail") if isinstance(res, dict) and "thumbnail" in res else res
        if not isinstance(candidate, dict) or candidate.get("mime_type") != "image/jpeg":
            return None
        n_bytes = candidate.get("bytes")
        data_b64 = candidate.get("data_b64")
        if (
            isinstance(n_bytes, bool)
            or not isinstance(n_bytes, int)
            or not (1 <= n_bytes <= MAX_COVER_THUMB_BYTES)
            or not isinstance(data_b64, str)
            or not data_b64
        ):
            return None
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except ValueError:
            return None
        if not (1 <= len(raw) <= MAX_COVER_THUMB_BYTES):
            return None
        return dict(candidate)

    async def _active_private_priority_map(self, current: float) -> dict[str, str]:
        async with self.store.lock:
            if not await self._table_exists("bili_private_share_priority"):
                return {}
            rows = await self.store.all(
                "SELECT bvid, session_scope FROM bili_private_share_priority WHERE expires_at>?",
                (current,),
            )
        return {str(r[0]): str(r[1]) for r in rows}

    async def _kv_actions_by_bvid(self, bvids: list[str]) -> dict[str, list[str]]:
        if not bvids:
            return {}
        wanted = set(bvids)
        grouped: dict[str, set[str]] = {}
        actions_log = await self._kv_get("actions_log")
        if isinstance(actions_log, list):
            for act in actions_log:
                if (
                    isinstance(act, dict)
                    and act.get("status") == "done"
                    and act.get("bvid") in wanted
                    and act.get("kind")
                ):
                    grouped.setdefault(str(act["bvid"]), set()).add(str(act["kind"]))
        watched_index = await self._kv_get("watched_index")
        if isinstance(watched_index, dict):
            items = watched_index.get("items")
            if isinstance(items, dict):
                for bv in bvids:
                    for kind in (items.get(bv) or {}).get("actions") or []:
                        grouped.setdefault(bv, set()).add(str(kind))
        return {k: sorted(v) for k, v in grouped.items()}

    async def _legacy_actions_by_bvid(self, bvids: list[str]) -> dict[str, list[str]]:
        if not bvids or not await self._table_exists("bili_actions"):
            return {}
        slots = ",".join("?" for _ in bvids)
        rows = await self.store.all(
            f"SELECT bvid, kind FROM bili_actions WHERE status='done' AND bvid IN ({slots})",
            tuple(bvids),
        )
        grouped: dict[str, set[str]] = {}
        for row in rows:
            grouped.setdefault(str(row[0]), set()).add(str(row[1]))
        return {k: sorted(v) for k, v in grouped.items()}

    async def _lookup_watched_fallback(
        self, bvid: str, *, message: Message | None, notes_limit: int, secrets: list[str]
    ) -> dict[str, Any] | None:
        now = self.clock()
        scope = (
            self.store.session_scope(message)
            if message is not None and message.kind == "private"
            else ""
        )
        prio_map = await self._active_private_priority_map(now)
        if bvid in prio_map and prio_map[bvid] != scope:
            return None

        watched_index = await self._kv_get("watched_index")
        item: dict[str, Any] | None = None
        if isinstance(watched_index, dict):
            items = watched_index.get("items")
            if isinstance(items, dict):
                raw_item = items.get(bvid)
                if isinstance(raw_item, dict):
                    if raw_item.get("status") != "done" or not raw_item.get("has_summary", True):
                        return None
                    item_visible, _ = _private_priority_visible(
                        raw_item, session_scope=scope, now=now
                    )
                    if not item_visible:
                        return None
                    item = raw_item
        doc = await self._kv_get(f"watched.{bvid}")
        if isinstance(doc, dict) and doc.get("summary"):
            doc_visible, _ = _private_priority_visible(doc, session_scope=scope, now=now)
            if not doc_visible:
                return None
            try:
                notes = redact_public_summary(
                    safe_output(str(doc["summary"]), secrets, limit=notes_limit)
                )
            except Rejected:
                return None
            if not notes:
                return None
            created = (
                _finite_float(doc.get("created"))
                or (_finite_float(item.get("created")) if item else None)
                or 0.0
            )
            kv_acts = (await self._kv_actions_by_bvid([bvid])).get(bvid, [])
            doc_acts = [str(a) for a in (doc.get("actions") or [])]
            return {
                "already_watched_in_patrol": True,
                "watched_at": datetime.fromtimestamp(created, self.zone).strftime("%Y-%m-%d %H:%M"),
                "actions_taken": sorted(set([*kv_acts, *doc_acts])),
                "prior_patrol_notes": notes,
            }

        async with self.store.lock:
            if not await self._table_exists("bili_watched_history"):
                return None
            has_prio = await self._table_exists("bili_private_share_priority")
            if has_prio:
                row = await self.store.one(
                    "SELECT h.created, h.summary FROM bili_watched_history h "
                    "LEFT JOIN bili_private_share_priority p ON p.bvid=h.bvid AND p.expires_at>? "
                    "WHERE h.bvid=? AND h.status='done' AND h.summary IS NOT NULL "
                    "AND (p.bvid IS NULL OR p.session_scope=?)",
                    (now, bvid, scope),
                )
            else:
                row = await self.store.one(
                    "SELECT created, summary FROM bili_watched_history "
                    "WHERE bvid=? AND status='done' AND summary IS NOT NULL",
                    (bvid,),
                )
            if row is None:
                return None
            actions = (await self._legacy_actions_by_bvid([bvid])).get(bvid, [])
        try:
            raw_summary = self.store.vault.open("bili-learn:" + bvid, row[1])
            notes = redact_public_summary(safe_output(str(raw_summary), secrets, limit=notes_limit))
        except Exception:
            return None
        if not notes:
            return None
        return {
            "already_watched_in_patrol": True,
            "watched_at": datetime.fromtimestamp(float(row[0]), self.zone).strftime(
                "%Y-%m-%d %H:%M"
            ),
            "actions_taken": actions,
            "prior_patrol_notes": notes,
        }

    async def lookup_watched(
        self, bvid: str, *, message: Message | None = None, limit: int = 360
    ) -> dict[str, Any] | None:
        if not isinstance(bvid, str) or not BVID_RE.fullmatch(bvid):
            return None
        notes_limit = min(1200, max(1, int(limit)))
        scope = (
            self.store.session_scope(message)
            if message is not None and message.kind == "private"
            else ""
        )
        prio_map = await self._active_private_priority_map(self.clock())
        if bvid in prio_map and prio_map[bvid] != scope:
            return None
        secrets = self._all_secrets()
        proxy = self._online_proxy()
        if proxy is not None:
            try:
                res = await proxy.call_raw_rpc(
                    "bili.lookup_watched",
                    {"bvid": bvid, "limit": notes_limit, "session_scope": scope},
                )
            except Rejected as exc:
                if str(exc) in _RPC_TRANSPORT_ERRORS:
                    return await self._lookup_watched_fallback(
                        bvid, message=message, notes_limit=notes_limit, secrets=secrets
                    )
                raise
            if not isinstance(res, dict) or not res.get("found"):
                return None
            entry = res.get("entry")
            if not isinstance(entry, dict):
                return None
            try:
                notes = redact_public_summary(
                    safe_output(
                        str(entry.get("prior_patrol_notes") or ""),
                        secrets,
                        limit=notes_limit,
                    )
                )
            except Rejected:
                return None
            if not notes:
                return None
            return {
                "already_watched_in_patrol": True,
                "watched_at": str(entry.get("watched_at") or ""),
                "actions_taken": [str(a) for a in (entry.get("actions_taken") or [])],
                "prior_patrol_notes": notes,
            }

        return await self._lookup_watched_fallback(
            bvid, message=message, notes_limit=notes_limit, secrets=secrets
        )

    async def _recent_surfed_fallback(
        self,
        *,
        limit: int,
        max_age: float,
        current: float,
        message: Message | None,
        secrets: list[str],
    ) -> list[dict[str, Any]]:
        scope = (
            self.store.session_scope(message)
            if message is not None and message.kind == "private"
            else ""
        )
        prio_map = await self._active_private_priority_map(current)
        watched_index = await self._kv_get("watched_index")
        if isinstance(watched_index, dict) and isinstance(watched_index.get("items"), dict):
            eligible: list[tuple[str, dict[str, Any], bool]] = []
            for bv, item in watched_index["items"].items():
                if (
                    not isinstance(item, dict)
                    or item.get("status") != "done"
                    or not item.get("has_summary", True)
                    or (_finite_float(item.get("created")) or 0.0) < current - max_age
                ):
                    continue
                if bv in prio_map and prio_map[bv] != scope:
                    continue
                item_visible, item_prio = _private_priority_visible(
                    item, session_scope=scope, now=current
                )
                if not item_visible:
                    continue
                is_prio = item_prio or (bool(scope) and prio_map.get(bv) == scope)
                eligible.append((bv, item, is_prio))
            eligible.sort(
                key=lambda triple: (
                    1 if triple[2] else 0,
                    _finite_float(triple[1].get("created")) or 0.0,
                ),
                reverse=True,
            )
            actions_map = await self._kv_actions_by_bvid([bv for bv, _, _ in eligible[: limit * 2]])
            results: list[dict[str, Any]] = []
            for bv, item, _ in eligible:
                if len(results) >= limit:
                    break
                doc = await self._kv_get(f"watched.{bv}")
                if not isinstance(doc, dict) or not doc.get("summary"):
                    continue
                doc_visible, _ = _private_priority_visible(doc, session_scope=scope, now=current)
                if not doc_visible:
                    continue
                try:
                    notes = redact_public_summary(
                        safe_output(str(doc["summary"]), secrets, limit=220)
                    )
                except Rejected:
                    continue
                if not notes:
                    continue
                created = (
                    _finite_float(doc.get("created")) or _finite_float(item.get("created")) or 0.0
                )
                entry: dict[str, Any] = {
                    "bvid": bv,
                    "watched_at": datetime.fromtimestamp(created, self.zone).strftime(
                        "%m-%d %H:%M"
                    ),
                    "notes": notes,
                }
                doc_acts = [str(a) for a in (doc.get("actions") or [])]
                acts = sorted(set([*doc_acts, *actions_map.get(bv, [])]))
                if acts:
                    entry["actions"] = acts
                results.append(entry)
            return results

        async with self.store.lock:
            if not await self._table_exists("bili_watched_history"):
                return []
            has_prio = await self._table_exists("bili_private_share_priority")
            if has_prio:
                rows = await self.store.all(
                    "SELECT h.bvid, h.created, h.summary FROM bili_watched_history h "
                    "LEFT JOIN bili_private_share_priority p ON p.bvid=h.bvid AND p.expires_at>? "
                    "WHERE h.status='done' AND h.summary IS NOT NULL AND h.created>=? "
                    "AND (p.bvid IS NULL OR p.session_scope=?) "
                    "ORDER BY (p.bvid IS NOT NULL) DESC, h.created DESC LIMIT ?",
                    (current, current - max_age, scope, limit),
                )
            else:
                rows = await self.store.all(
                    "SELECT bvid, created, summary FROM bili_watched_history "
                    "WHERE status='done' AND summary IS NOT NULL AND created>=? "
                    "ORDER BY created DESC LIMIT ?",
                    (current - max_age, limit),
                )
            actions = await self._legacy_actions_by_bvid([str(r[0]) for r in rows])

        items_out: list[dict[str, Any]] = []
        for bvid_val, created, sealed in rows:
            bv = str(bvid_val)
            try:
                raw_summary = self.store.vault.open("bili-learn:" + bv, sealed)
                notes = redact_public_summary(safe_output(str(raw_summary), secrets, limit=220))
            except Exception:
                continue
            if not notes:
                continue
            entry = {
                "bvid": bv,
                "watched_at": datetime.fromtimestamp(float(created), self.zone).strftime(
                    "%m-%d %H:%M"
                ),
                "notes": notes,
            }
            if actions.get(bv):
                entry["actions"] = actions[bv]
            items_out.append(entry)
        return items_out

    async def recent_surfed(
        self,
        *,
        limit: int = 4,
        max_age: float = 172800.0,
        now: float | None = None,
        message: Message | None = None,
    ) -> list[dict[str, Any]]:
        current = self.clock() if now is None else float(now)
        max_items = max(1, int(limit))
        scope = (
            self.store.session_scope(message)
            if message is not None and message.kind == "private"
            else ""
        )
        prio_map = await self._active_private_priority_map(current)
        secrets = self._all_secrets()
        proxy = self._online_proxy()
        if proxy is not None:
            try:
                res = await proxy.call_raw_rpc(
                    "bili.recent_surfed",
                    {
                        "limit": max_items,
                        "max_age": float(max_age),
                        "now": current,
                        "session_scope": scope,
                    },
                )
            except Rejected as exc:
                if str(exc) in _RPC_TRANSPORT_ERRORS:
                    return await self._recent_surfed_fallback(
                        limit=max_items,
                        max_age=float(max_age),
                        current=current,
                        message=message,
                        secrets=secrets,
                    )
                raise
            raw_items = res.get("items") if isinstance(res, dict) else None
            if not isinstance(raw_items, list):
                return []
            out: list[dict[str, Any]] = []
            for item in raw_items:
                if len(out) >= max_items:
                    break
                if not isinstance(item, dict):
                    continue
                bv = str(item.get("bvid") or "")
                if not BVID_RE.fullmatch(bv):
                    continue
                if bv in prio_map and prio_map[bv] != scope:
                    continue
                try:
                    notes = redact_public_summary(
                        safe_output(str(item.get("notes") or ""), secrets, limit=220)
                    )
                except Rejected:
                    continue
                if not notes:
                    continue
                cleaned: dict[str, Any] = {
                    "bvid": bv,
                    "watched_at": str(item.get("watched_at") or ""),
                    "notes": notes,
                }
                if isinstance(item.get("actions"), list) and item["actions"]:
                    cleaned["actions"] = [str(a) for a in item["actions"]]
                out.append(cleaned)
            return out

        return await self._recent_surfed_fallback(
            limit=max_items,
            max_age=float(max_age),
            current=current,
            message=message,
            secrets=secrets,
        )

    async def _pending_drafts_count(self) -> int:
        drafts = getattr(self.svc, "bili_drafts", None)
        if drafts is None or not hasattr(drafts, "pending_count"):
            return 0
        try:
            return int(await drafts.pending_count())
        except Exception:
            return 0

    async def _offline_status_snapshot(self) -> dict[str, Any]:
        env_policy = _env_policy_dict(self.s)
        policy = dict(env_policy)
        policy_source = "env"

        kv_policy = await self._kv_get("policy")
        if isinstance(kv_policy, dict):
            cleaned = {k: v for k, v in kv_policy.items() if k not in {"times", "jitter_minutes"}}
            policy = _clean_policy_dict(cleaned, env_policy)
            policy_source = "sqlite"
        else:
            async with self.store.lock:
                has_admin = await self._table_exists("admin_config")
                row = (
                    await self.store.one(
                        "SELECT payload FROM admin_config WHERE key='bili_account'"
                    )
                    if has_admin
                    else None
                )
            if row is not None:
                try:
                    saved = self.store.vault.open("admin:bili_account", row[0])
                except Exception:
                    saved = None
                if isinstance(saved, dict):
                    cleaned = {
                        k: v for k, v in saved.items() if k not in {"times", "jitter_minutes"}
                    }
                    policy = _clean_policy_dict(cleaned, env_policy)
                    policy_source = "sqlite"

        creds, cred_source = await self._load_credentials_from_store()
        account_state = await self._load_account_state_from_store() or {}
        blocked_until = _finite_float(account_state.get("blocked_until")) or 0.0
        if blocked_until > self.blocked_until:
            self.blocked_until = blocked_until
        account_obj = account_state.get("account")
        mid = str(account_obj.get("mid") or "") if isinstance(account_obj, dict) else ""
        account_mask = ("…" + mid[-4:]) if mid else None
        dev = account_state.get("buvid4_device")
        buvid4_status = (
            "configured"
            if creds.get("buvid4")
            else str(dev.get("status") or "not_attempted")
            if isinstance(dev, dict)
            else "not_attempted"
        )
        buvid4_attempted_at = (
            _finite_float(dev.get("attempted_at")) if isinstance(dev, dict) else None
        )

        tz_name = str(getattr(self.s, "bot_timezone", "Asia/Shanghai"))
        day = datetime.fromtimestamp(self.clock(), self.zone).date().isoformat()

        runs: list[dict[str, Any]] = []
        kv_runs = await self._kv_get("recent_runs")
        if isinstance(kv_runs, list):
            valid_runs = [dict(r) for r in kv_runs if isinstance(r, dict)]
            valid_runs.sort(key=lambda r: _finite_float(r.get("created")) or 0.0, reverse=True)
            runs = [
                {
                    "day": str(r.get("day") or ""),
                    "slot": str(r.get("slot") or ""),
                    "status": str(r.get("status") or ""),
                    "created": _finite_float(r.get("created")) or 0.0,
                    "reason": r.get("reason"),
                }
                for r in valid_runs[:10]
            ]
        else:
            async with self.store.lock:
                if await self._table_exists("bili_patrol_runs"):
                    rows = await self.store.all(
                        "SELECT day, slot, status, created, reason "
                        "FROM bili_patrol_runs ORDER BY created DESC LIMIT 10"
                    )
                    runs = [dict(r) for r in rows]

        actions_today = 0
        uncertain_actions = 0
        kv_actions = await self._kv_get("actions_log")
        if isinstance(kv_actions, list):
            for act in kv_actions:
                if not isinstance(act, dict):
                    continue
                if act.get("day") == day:
                    actions_today += 1
                if act.get("status") == "uncertain":
                    uncertain_actions += 1
        else:
            async with self.store.lock:
                if await self._table_exists("bili_actions"):
                    actions_today = (
                        await self.store.one(
                            "SELECT COUNT(*) FROM bili_actions WHERE day=?", (day,)
                        )
                    )[0]
                    uncertain_actions = (
                        await self.store.one(
                            "SELECT COUNT(*) FROM bili_actions WHERE status='uncertain'"
                        )
                    )[0]

        watched_counts = {
            "done": 0,
            "processing": 0,
            "retryable": 0,
            "uncertain": 0,
            "exhausted": 0,
        }
        kv_index = await self._kv_get("watched_index")
        if isinstance(kv_index, dict) and isinstance(kv_index.get("items"), dict):
            for item in kv_index["items"].values():
                if not isinstance(item, dict):
                    continue
                st = item.get("status")
                if st == "done" and item.get("has_summary", True):
                    watched_counts["done"] += 1
                elif st in {"reading", "analyzing"}:
                    watched_counts["processing"] += 1
                elif st == "retryable":
                    watched_counts["retryable"] += 1
                    if int(item.get("attempts") or 0) >= 3:
                        watched_counts["exhausted"] += 1
                elif st in {"uncertain", "attempted"} or (
                    st == "done" and not item.get("has_summary", True)
                ):
                    watched_counts["uncertain"] += 1
        else:
            async with self.store.lock:
                if await self._table_exists("bili_watched_history"):
                    has_prog = await self._table_exists("bili_watch_progress")
                    if has_prog:
                        row = await self.store.one(
                            "SELECT "
                            "COUNT(*) FILTER "
                            "(WHERE h.status='done' AND length(h.summary)>0) AS done, "
                            "COUNT(*) FILTER "
                            "(WHERE h.status IN ('reading','analyzing')) AS processing, "
                            "COUNT(*) FILTER (WHERE h.status='retryable') AS retryable, "
                            "COUNT(*) FILTER (WHERE h.status IN ('uncertain','attempted') OR "
                            "(h.status='done' AND COALESCE(length(h.summary),0)=0)) AS uncertain, "
                            "COUNT(*) FILTER "
                            "(WHERE h.status='retryable' AND p.attempts>=3) AS exhausted "
                            "FROM bili_watched_history h "
                            "LEFT JOIN bili_watch_progress p ON p.bvid=h.bvid"
                        )
                    else:
                        row = await self.store.one(
                            "SELECT "
                            "COUNT(*) FILTER "
                            "(WHERE status='done' AND length(summary)>0) AS done, "
                            "COUNT(*) FILTER "
                            "(WHERE status IN ('reading','analyzing')) AS processing, "
                            "COUNT(*) FILTER (WHERE status='retryable') AS retryable, "
                            "COUNT(*) FILTER (WHERE status IN ('uncertain','attempted') OR "
                            "(status='done' AND COALESCE(length(summary),0)=0)) AS uncertain, "
                            "0 AS exhausted FROM bili_watched_history"
                        )
                    if row is not None:
                        watched_counts = dict(row)

        kv_creds_raw = await self._kv_get("credentials")
        has_refresh_token = False
        if isinstance(kv_creds_raw, dict):
            raw_rt = kv_creds_raw.get("refresh_token")
            if not raw_rt and isinstance(kv_creds_raw.get("creds"), dict):
                raw_rt = kv_creds_raw["creds"].get("refresh_token")
            has_refresh_token = isinstance(raw_rt, str) and bool(raw_rt.strip())

        followed_items = _normalize_follow_items(await self._kv_get("followed_ups"))
        auto_followed_count = sum(1 for item in followed_items if _is_active_follow(item))
        pending_drafts_count = await self._pending_drafts_count()

        return {
            "config": policy,
            "source": policy_source,
            "environment": env_policy,
            "credentials": {key: bool(creds.get(key)) for key in CREDENTIAL_KEYS},
            "credential_source": cred_source,
            "buvid4_autofill": {
                "status": buvid4_status,
                "attempted_at": buvid4_attempted_at,
            },
            "cookie_refresh": {
                "configured": has_refresh_token,
                "status": account_state.get("refresh_status")
                or ("ready" if has_refresh_token else "unconfigured"),
                "last_check_at": _finite_float(account_state.get("last_refresh_check_at")),
                "last_refreshed_at": _finite_float(account_state.get("last_refreshed_at")),
            },
            "account_mask": account_mask,
            "coin_balance": _coin_balance_from_account(account_state),
            "auto_followed_count": auto_followed_count,
            "pending_drafts_count": pending_drafts_count,
            "checked_at": _finite_float(account_state.get("checked_at")),
            "cooldown_until": blocked_until,
            "last_error": account_state.get("last_error"),
            "recent_runs": runs,
            "actions_today": actions_today,
            "watched_count": watched_counts["done"],
            "watch_history_counts": watched_counts,
            "uncertain_actions": uncertain_actions,
            "scheduler": "life_engine",
            "timezone": tz_name,
            "heartbeat_supported": False,
            "plugin_offline": True,
        }

    async def status(self) -> dict[str, Any]:
        proxy = self._online_proxy()
        if proxy is not None:
            try:
                res = await proxy.call_raw_rpc("bili.account.status", {})
            except Rejected as exc:
                if str(exc) in _RPC_TRANSPORT_ERRORS:
                    return await self._offline_status_snapshot()
                raise
            if isinstance(res, dict):
                out = dict(res)
                if isinstance(out.get("credentials"), dict):
                    out["credentials"] = {
                        k: bool(out["credentials"].get(k)) for k in CREDENTIAL_KEYS
                    }
                cooldown = _finite_float(out.get("cooldown_until"))
                if cooldown is not None and cooldown >= 0.0:
                    self.blocked_until = cooldown
                out.setdefault("coin_balance", None)
                out.setdefault("auto_followed_count", 0)
                out["pending_drafts_count"] = await self._pending_drafts_count()
                return out
        return await self._offline_status_snapshot()

    async def set_policy(self, value: Any) -> dict[str, Any]:
        proxy = self._require_online_proxy(unavailable_code="bilibili_module_unavailable")
        if value is None:
            res = await proxy.call_raw_rpc("bili.account.reset_policy", {})
        else:
            payload = value.model_dump() if hasattr(value, "model_dump") else dict(value)
            res = await proxy.call_raw_rpc("bili.account.set_policy", payload)
        self.policy_epoch += 1
        if isinstance(res, dict):
            out = dict(res)
            if isinstance(out.get("credentials"), dict):
                out["credentials"] = {k: bool(out["credentials"].get(k)) for k in CREDENTIAL_KEYS}
            out.setdefault("coin_balance", None)
            out.setdefault("auto_followed_count", 0)
            out["pending_drafts_count"] = await self._pending_drafts_count()
            return out
        return await self.status()

    async def update_credentials(self, update: Any) -> dict[str, Any]:
        proxy = self._require_online_proxy(unavailable_code="bilibili_module_unavailable")
        payload = update.model_dump() if hasattr(update, "model_dump") else dict(update)
        try:
            res = await proxy.call_raw_rpc("bili.account.update_credentials", payload)
        except Rejected:
            raise
        except Exception:
            raise Rejected("bilibili_module_unavailable") from None
        self._cred_update_seq += 1
        self.credentials_epoch += 1
        creds, _ = await self._load_credentials_from_store()
        merged_creds = dict(creds)
        raw_rt = ""
        if isinstance(payload, dict) and not payload.get("clear"):
            for k in CREDENTIAL_KEYS:
                raw_val = payload.get(k)
                if isinstance(raw_val, str) and raw_val:
                    merged_creds[k] = raw_val
            if isinstance(payload.get("refresh_token"), str) and payload.get("refresh_token"):
                raw_rt = payload["refresh_token"]
        if isinstance(payload, dict) and payload.get("clear_cooldown"):
            self.blocked_until = 0.0
        self._protect_secrets(merged_creds, refresh_token=raw_rt)
        if isinstance(res, dict):
            out = dict(res)
            if isinstance(out.get("credentials"), dict):
                out["credentials"] = {k: bool(out["credentials"].get(k)) for k in CREDENTIAL_KEYS}
            return out
        return await self.status()

    async def _protect_stored_credentials(self) -> dict[str, str]:
        creds, _ = await self._load_credentials_from_store()
        kv_creds = await self._kv_get("credentials")
        rt = ""
        if isinstance(kv_creds, dict):
            raw_rt = kv_creds.get("refresh_token")
            if isinstance(raw_rt, str) and raw_rt:
                rt = raw_rt
        self._protect_secrets(creds, refresh_token=rt)
        return creds

    async def qr_start(self) -> dict[str, Any]:
        proxy = self._require_online_proxy(unavailable_code="bilibili_module_unavailable")
        res = await proxy.call_raw_rpc("bili.account.qr_start", {}, timeout=30.0)
        return dict(res) if isinstance(res, dict) else {}

    async def qr_poll(self, qrcode_key: str) -> dict[str, Any]:
        proxy = self._require_online_proxy(unavailable_code="bilibili_module_unavailable")
        res = await proxy.call_raw_rpc(
            "bili.account.qr_poll", {"qrcode_key": qrcode_key}, timeout=30.0
        )
        out = dict(res) if isinstance(res, dict) else {}
        if out.get("status") == "confirmed":
            self._cred_update_seq += 1
            self.credentials_epoch += 1
            self.blocked_until = 0.0
            await self._protect_stored_credentials()
        return out

    async def refresh_cookie(self, *, force: bool = True) -> dict[str, Any]:
        proxy = self._require_online_proxy(unavailable_code="bilibili_module_unavailable")
        try:
            res = await proxy.call_raw_rpc(
                "bili.account.refresh_cookie", {"force": bool(force)}, timeout=45.0
            )
        except Rejected as exc:
            code = str(exc)
            if code in _RISK_CODES or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in _RISK_CODES))
            raise
        out = dict(res) if isinstance(res, dict) else {}
        if out.get("refreshed"):
            self._cred_update_seq += 1
            self.credentials_epoch += 1
            self.blocked_until = 0.0
            await self._protect_stored_credentials()
        return out

    async def nav(self) -> dict[str, Any]:
        proxy = self._require_online_proxy(
            check_enabled=True, unavailable_code="bilibili_module_unavailable"
        )
        try:
            res = await proxy.call_raw_rpc("bili.account.nav", {}, timeout=30.0)
        except Rejected as exc:
            code = str(exc)
            if code in _RISK_CODES or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in _RISK_CODES))
            raise
        return dict(res) if isinstance(res, dict) else {}

    async def run_once(self, slot: str | None = None) -> dict[str, Any]:
        proxy = self._require_online_proxy(
            check_enabled=True, unavailable_code="bilibili_module_unavailable"
        )
        try:
            res = await proxy.call_raw_rpc("bili.account.run_once", {"slot": slot}, timeout=1500.0)
        except Rejected as exc:
            code = str(exc)
            if code in _RISK_CODES or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in _RISK_CODES))
            raise
        if isinstance(res, dict) and res.get("status") == "failed":
            reason = res.get("reason")
            if reason in _RISK_CODES or reason == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(reason in _RISK_CODES))
        return dict(res) if isinstance(res, dict) else {}

    async def _call_plugin_rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        rpc_timeout: float = 30.0,
        check_enabled: bool = True,
    ) -> Any:
        proxy = self._require_online_proxy(
            check_enabled=check_enabled, unavailable_code="bilibili_module_unavailable"
        )
        try:
            return await proxy.call_raw_rpc(method, params, timeout=rpc_timeout)
        except Rejected as exc:
            code = str(exc)
            if code in _RISK_CODES or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in _RISK_CODES))
            raise

    async def search(
        self,
        keyword: str,
        *,
        search_type: str = "video",
        page: int = 1,
        limit: int = 10,
    ) -> dict[str, Any]:
        kw = clean_text(str(keyword or ""))[:100].strip()
        if not kw:
            raise Rejected("invalid_search_keyword")
        if search_type not in BILI_SEARCH_TYPES:
            raise Rejected("invalid_search_type")
        page_num = max(1, min(10, int(page))) if not isinstance(page, bool) else 1
        lim = max(1, min(20, int(limit))) if not isinstance(limit, bool) else 10
        res = await self._call_plugin_rpc(
            "bili.search",
            {"keyword": kw, "search_type": search_type, "page": page_num, "limit": lim},
            rpc_timeout=30.0,
        )
        items = (
            res.get("items") if isinstance(res, dict) and isinstance(res.get("items"), list) else []
        )
        return {
            "items": list(items[:lim]),
            "keyword": kw,
            "search_type": search_type,
        }

    async def trending(
        self,
        *,
        rid: int | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        if rid is not None:
            if isinstance(rid, bool) or not isinstance(rid, int) or rid not in RANKING_ALLOWED_RIDS:
                raise Rejected("invalid_ranking_rid")
        lim = max(1, min(20, int(limit))) if not isinstance(limit, bool) else 15
        res = await self._call_plugin_rpc(
            "bili.trending",
            {"rid": rid, "limit": lim},
            rpc_timeout=30.0,
        )
        items = (
            res.get("items") if isinstance(res, dict) and isinstance(res.get("items"), list) else []
        )
        return {
            "items": list(items[:lim]),
            "rid": rid,
        }

    async def browse(
        self,
        kind: str,
        *,
        media_id: str = "",
        limit: int = 15,
    ) -> dict[str, Any]:
        if not isinstance(kind, str) or kind not in BILI_BROWSE_KINDS:
            raise Rejected("invalid_browse_kind")
        clean_media = str(media_id or "").strip()
        if clean_media and not MID_RE.fullmatch(clean_media):
            raise Rejected("invalid_media_id")
        lim = max(1, min(20, int(limit))) if not isinstance(limit, bool) else 15
        res = await self._call_plugin_rpc(
            "bili.browse",
            {"kind": kind, "media_id": clean_media, "limit": lim},
            rpc_timeout=30.0,
        )
        items = (
            res.get("items") if isinstance(res, dict) and isinstance(res.get("items"), list) else []
        )
        return {
            "items": list(items[:lim]),
            "kind": kind,
        }

    async def list_follows(self) -> dict[str, Any]:
        policy = await self.load_effective_policy()
        default_max = int(policy.get("max_auto_follow_total", 20))
        proxy = self._online_proxy()
        if proxy is not None:
            try:
                res = await proxy.call_raw_rpc("bili.follows.list", {}, timeout=15.0)
                if isinstance(res, dict):
                    items = _normalize_follow_items(res.get("items"))
                    raw_max = res.get("max_total")
                    max_total = (
                        int(raw_max)
                        if isinstance(raw_max, int)
                        and not isinstance(raw_max, bool)
                        and raw_max > 0
                        else default_max
                    )
                    active_total = sum(1 for item in items if _is_active_follow(item))
                    raw_total = res.get("total")
                    total = (
                        int(raw_total)
                        if isinstance(raw_total, int)
                        and not isinstance(raw_total, bool)
                        and raw_total >= 0
                        else active_total
                    )
                    return {"items": items, "total": total, "max_total": max_total}
            except Rejected as exc:
                if str(exc) not in _RPC_TRANSPORT_ERRORS:
                    raise
        items = _normalize_follow_items(await self._kv_get("followed_ups"))
        active_total = sum(1 for item in items if _is_active_follow(item))
        return {"items": items, "total": active_total, "max_total": default_max}

    async def unfollow_up(self, mid: str) -> dict[str, Any]:
        clean_mid = str(mid or "").strip()
        if not MID_RE.fullmatch(clean_mid):
            raise Rejected("invalid_mid")
        res = await self._call_plugin_rpc(
            "bili.follows.unfollow",
            {"mid": clean_mid},
            rpc_timeout=30.0,
            check_enabled=False,
        )
        status_val = (
            str(res.get("status") or "unfollowed") if isinstance(res, dict) else "unfollowed"
        )
        return {"ok": True, "mid": clean_mid, "status": status_val}

    async def poll_inbox(self) -> dict[str, Any]:
        res = await self._call_plugin_rpc(
            "bili.inbox.poll", {}, rpc_timeout=45.0, check_enabled=True
        )
        raw_counts = (
            res.get("inbox_counts")
            if isinstance(res, dict) and isinstance(res.get("inbox_counts"), dict)
            else {}
        )
        raw_dm = res.get("owner_dm_videos", 0) if isinstance(res, dict) else 0
        dm_count = int(raw_dm) if isinstance(raw_dm, int) and not isinstance(raw_dm, bool) else 0

        def _safe_int(val: Any) -> int:
            return (
                int(val) if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else 0
            )

        summary = clean_text(str(res.get("summary") or ""))[:600] if isinstance(res, dict) else ""
        return {
            "ok": True,
            "owner_dm_videos": max(0, dm_count),
            "inbox_counts": {
                "reply": _safe_int(raw_counts.get("reply")),
                "at": _safe_int(raw_counts.get("at")),
                "like": _safe_int(raw_counts.get("like")),
            },
            "summary": summary,
        }


BiliBridge = RemoteBiliWatcher


def _bili_private_handles(session: Any) -> dict[str, dict[str, Any]]:
    return session.domain_state.setdefault("bili_private_handles", {})


def _bili_on_session_close(_bus: Any, session: Any) -> None:
    handles = session.domain_state.pop("bili_private_handles", None)
    if isinstance(handles, dict):
        handles.clear()


async def _bili_on_world_event(
    bus: Any,
    _session: Any,
    event_type: str,
    raw_payload: dict[str, Any],
    frame: dict[str, Any],
) -> None:
    if event_type != "bili_video_watched":
        return
    raw_report = frame.get("report_text")
    raw_longnick = frame.get("mood_longnick")
    if isinstance(raw_report, str) and raw_report.strip():
        if not raw_payload.get("private_first") or raw_payload.get("owner_private"):
            report_target = owner_target(
                bus.s,
                getattr(bus.s, "owner_delivery_platform", "onebot"),
                bus.clock(),
                "patrol-report",
            )
            if report_target is not None and hasattr(bus.store, "save_report"):
                try:
                    redacted_report = redact_public_summary(
                        safe_output(raw_report, bus.all_secrets(), limit=1100)
                    )
                except Rejected:
                    redacted_report = ""
                if redacted_report:
                    await bus.store.save_report(
                        bus.store.subject(report_target),
                        redacted_report,
                        public=not bool(raw_payload.get("private_first")),
                    )
    if (
        isinstance(raw_longnick, str)
        and raw_longnick.strip()
        and not raw_payload.get("private_first")
        and (registry := getattr(bus.service, "modules", None)) is not None
        and hasattr(registry, "apply_presence")
    ):
        await registry.apply_presence(raw_longnick[:80], kind="patrol")


async def _bili_on_world_activity(
    bus: Any,
    session: Any,
    frame: dict[str, Any],
    updated_at: float,
) -> None:
    if session.plugin_id != "bilibili_surf":
        raise Rejected("plugin_scope_rejected")
    active = frame.get("active")
    if not isinstance(active, bool):
        raise Rejected("plugin_invalid_schema")
    ws = getattr(bus.service, "world_state", None)
    if ws is not None and hasattr(ws, "experience"):
        exp = ws.experience
        if not getattr(exp, "ready", True) and hasattr(ws, "initialize"):
            await ws.initialize()
        await exp.bili_reading(active, updated_at)


def _bili_sanitize_node_response(
    bus: Any,
    _session: Any,
    action: str,
    raw_obj: dict[str, Any],
) -> Any:
    if action.startswith("bili."):
        return _scrub_json_secrets(raw_obj, bus.all_secrets())
    return _sanitize_payload(raw_obj, bus.s)


async def _next_bili_private_topic(
    bus: Any,
    sessions: Any,
    session_list: list[tuple[str, Message]],
    secrets_list: list[str],
) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    for _, msg in session_list:
        if msg.kind != "private" or not permits_chat_export(msg, bus.s, "bilibili_surf"):
            continue
        try:
            epoch, turns = await sessions.private_request_window(msg)
        except Exception:
            continue
        candidates: list[dict[str, Any]] = []
        scope = bus.store.session_scope(msg)
        for item in turns:
            raw = str(item.get("text", ""))
            if item.get("role") != "user":
                continue
            video = re.search(r"视频|[Bb]站|哔哩哔哩|bilibili", raw, re.I)
            interest = re.search(r"想了解|感兴趣", raw)
            if not video and not interest:
                continue
            requested = video and re.search(r"找|想看|推荐|帮我|给我|有没有|求", raw)
            specificity = 2 if requested else int(bool(interest))
            try:
                text = redact_public_summary(safe_output(raw, secrets_list, limit=80))
            except Rejected:
                continue
            if not text:
                continue
            seq = item["seq"]
            event = item.get("event_id")
            receipt = bus.store.vault.digest(
                "bili-private-request-v1",
                scope,
                epoch,
                ("event", event) if event else ("seq", seq),
            )
            stamp = item.get("created_at")
            if (
                isinstance(stamp, bool)
                or not isinstance(stamp, int | float)
                or not math.isfinite(stamp)
            ):
                stamp = 0
            rank = (specificity, stamp, seq)
            candidates.append(
                {
                    "source": msg,
                    "epoch": epoch,
                    "receipt": receipt,
                    "text": text,
                    "priority": rank,
                    "scope": scope,
                }
            )
        if not candidates:
            continue
        keys = tuple(c["receipt"] for c in candidates)
        async with bus.store.lock:
            if await bus.table_exists("bili_served_private_topics"):
                rows = await bus.store.all(
                    "SELECT receipt FROM bili_served_private_topics WHERE receipt IN ("
                    + ",".join("?" for _ in keys)
                    + ")",
                    keys,
                )
                served = {r[0] for r in rows}
            else:
                served = set()
        for topic in candidates:
            if topic["receipt"] not in served and (
                best is None or topic["priority"] > best["priority"]
            ):
                best = topic
    return best


async def _handle_bili_memory_preferences(bus: Any, session: Any, frame: dict[str, Any]) -> None:
    if session.plugin_id != "bilibili_surf" or session.proxy is None:
        raise Rejected("plugin_scope_rejected")
    req_id = frame.get("id")
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
        raise Rejected("plugin_invalid_schema")
    if not session.proxy.enabled:
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": "module_disabled"},
        )
        return

    async with bus.store.transaction():
        await ensure_bili_private_tables(bus.store.db)
    sessions = getattr(bus.service, "sessions", None)
    runtime = getattr(bus.store, "runtime", None)
    if sessions is None or runtime is None or not hasattr(runtime, "sessions"):
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {"preferences": {}, "private_topic": None},
            },
        )
        return

    secrets_list = bus.all_secrets()
    try:
        session_list = await runtime.sessions()
    except Exception:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {"preferences": {}, "private_topic": None},
            },
        )
        return

    private = await _next_bili_private_topic(bus, sessions, session_list, secrets_list)
    if private is not None:
        preferred: Message = private["source"]
        owner_private = bool(is_persona_owner(preferred, bus.s))
        audience = private_event_audience(
            bus.s,
            preferred.user_id,
            platform=preferred.platform,
            bot_id=preferred.bot_id,
        )
        handle_id = uuid.uuid4().hex
        issued_at = bus.clock()
        handles = _bili_private_handles(session)
        stale_handles = [
            key
            for key, item in handles.items()
            if issued_at >= float(item.get("expires_at", 0.0))
            or int(item.get("commits", 0)) >= _BILI_PRIVATE_HANDLE_MAX_COMMITS
        ]
        for key in stale_handles:
            handles.pop(key, None)
        if len(handles) >= _MAX_BILI_PRIVATE_HANDLES:
            oldest_key = next(iter(handles))
            handles.pop(oldest_key, None)
        handles[handle_id] = {
            "source": preferred,
            "epoch": private["epoch"],
            "receipt": private["receipt"],
            "scope": private["scope"],
            "audience": audience,
            "owner_private": owner_private,
            "issued_at": issued_at,
            "expires_at": issued_at + _BILI_PRIVATE_HANDLE_TTL_SECONDS,
            "commits": 0,
        }
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {
                    "preferences": {
                        "recent_chat_topics": [private["text"]],
                        "private_topic_refs": ["recent_chat_topics:0"],
                    },
                    "private_topic": {
                        "handle": handle_id,
                        "owner_private": owner_private,
                        "audience": audience,
                        "session_scope": private["scope"],
                    },
                },
            },
        )
        return

    topics: dict[str, list[str]] = {}
    now = bus.clock()

    def add_topic(field_name: str, raw_val: str, *, count: int, length: int) -> None:
        values = topics.get(field_name, [])
        if len(values) >= count:
            return
        try:
            text = redact_public_summary(safe_output(raw_val, secrets_list, limit=length))
        except Rejected:
            return
        if text and text not in values:
            topics.setdefault(field_name, []).append(text)

    for _, msg in session_list[:20]:
        if msg.kind != "group" or not permits_chat_export(msg, bus.s, "bilibili_surf"):
            continue
        try:
            view = await sessions.dual.view(msg)
            snap = await sessions.snapshot(msg)
        except Exception:
            continue
        for entry in view.get("entries", []):
            if (
                not entry.get("deleted")
                and (not entry.get("expires") or entry["expires"] > now)
                and (entry.get("slot") == "preferences" or entry.get("kind") == "chronicle")
            ):
                add_topic("community_topics", str(entry.get("text", "")), count=10, length=120)
        for item in reversed(snap.get("recent_messages", [])[-6:]):
            if item.get("role") == "user":
                add_topic("recent_chat_topics", str(item.get("text", "")), count=5, length=80)

    await bus.send_frame(
        session,
        {
            "type": "kernel.result",
            "id": req_id,
            "ok": True,
            "result": {"preferences": topics, "private_topic": None},
        },
    )


async def _handle_bili_private_topic_commit(bus: Any, session: Any, frame: dict[str, Any]) -> None:
    if session.plugin_id != "bilibili_surf" or session.proxy is None:
        raise Rejected("plugin_scope_rejected")
    req_id = frame.get("id")
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
        raise Rejected("plugin_invalid_schema")
    if not session.proxy.enabled:
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": "module_disabled"},
        )
        return

    handle = frame.get("handle")
    bvid = frame.get("bvid")
    if not isinstance(handle, str) or not handle.strip() or len(handle) > 128:
        raise Rejected("plugin_invalid_schema")
    if not isinstance(bvid, str) or not BVID_RE.fullmatch(bvid):
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": "invalid_bvid"},
        )
        return

    now = bus.clock()
    handles = _bili_private_handles(session)
    entry = handles.get(handle)
    if entry is None:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_request_revoked",
            },
        )
        return
    if (
        now >= float(entry.get("expires_at", 0.0))
        or int(entry.get("commits", 0)) >= _BILI_PRIVATE_HANDLE_MAX_COMMITS
    ):
        handles.pop(handle, None)
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_request_revoked",
            },
        )
        return

    sessions = getattr(bus.service, "sessions", None)
    preferred: Message = entry["source"]
    try:
        current_epoch = (
            await sessions.current_epoch(preferred)
            if sessions is not None and hasattr(sessions, "current_epoch")
            else None
        )
    except Exception:
        current_epoch = None
    if (
        not permits_chat_export(preferred, bus.s, "bilibili_surf")
        or current_epoch != entry["epoch"]
    ):
        handles.pop(handle, None)
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_request_revoked",
            },
        )
        return

    now = bus.clock()
    if now >= float(entry.get("expires_at", 0.0)):
        handles.pop(handle, None)
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_request_revoked",
            },
        )
        return
    expires_at = now + _BILI_PRIVATE_SHARE_PRIORITY_SECONDS
    try:
        async with bus.store.transaction():
            await ensure_bili_private_tables(bus.store.db)
            await bus.store.db.execute(
                "INSERT OR IGNORE INTO bili_served_private_topics(receipt) VALUES (?)",
                (entry["receipt"],),
            )
            await bus.store.db.execute(
                "DELETE FROM bili_private_share_priority WHERE expires_at<=?",
                (now,),
            )
            await bus.store.db.execute(
                "INSERT OR REPLACE INTO bili_private_share_priority "
                "(bvid, session_scope, expires_at) VALUES (?,?,?)",
                (bvid, entry["scope"], expires_at),
            )
    except Exception:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_commit_failed",
            },
        )
        return

    commits = int(entry.get("commits", 0)) + 1
    entry["commits"] = commits
    if commits >= _BILI_PRIVATE_HANDLE_MAX_COMMITS:
        handles.pop(handle, None)

    await bus.send_frame(
        session,
        {
            "type": "kernel.result",
            "id": req_id,
            "ok": True,
            "result": {
                "committed": True,
                "owner_private": bool(entry["owner_private"]),
                "audience": str(entry["audience"]),
                "session_scope": str(entry["scope"]),
            },
        },
    )


async def _load_bus_bili_policy(bus: Any) -> dict[str, Any]:
    """Read current validated BiliPolicy directly from kernel store for frame-level gating."""
    watcher = getattr(bus.service, "bili_watcher", None)
    if watcher is not None and hasattr(watcher, "load_effective_policy"):
        return await watcher.load_effective_policy()
    env_policy = _env_policy_dict(bus.s)
    async with bus.store.lock:
        if await bus.table_exists("plugin_kv_state"):
            row = await bus.store.one(
                "SELECT payload FROM plugin_kv_state WHERE plugin_id=? AND state_key=?",
                ("bilibili_surf", "policy"),
            )
            if row is not None:
                try:
                    saved = bus.store.vault.open("plugin-kv:bilibili_surf:policy", row[0])
                except Exception:
                    saved = None
                if isinstance(saved, dict):
                    cleaned = {
                        k: v for k, v in saved.items() if k not in {"times", "jitter_minutes"}
                    }
                    return _clean_policy_dict(cleaned, env_policy)
        if await bus.table_exists("admin_config"):
            row = await bus.store.one("SELECT payload FROM admin_config WHERE key='bili_account'")
            if row is not None:
                try:
                    saved = bus.store.vault.open("admin:bili_account", row[0])
                except Exception:
                    saved = None
                if isinstance(saved, dict):
                    cleaned = {
                        k: v for k, v in saved.items() if k not in {"times", "jitter_minutes"}
                    }
                    return _clean_policy_dict(cleaned, env_policy)
    return env_policy


def _extract_frame_body(frame: dict[str, Any], primary_key: str) -> dict[str, Any]:
    if primary_key in frame:
        return frame
    nested = frame.get("payload")
    if isinstance(nested, dict):
        return nested
    return frame


async def _handle_bili_draft_create(bus: Any, session: Any, frame: dict[str, Any]) -> None:
    if session.plugin_id != "bilibili_surf" or session.proxy is None:
        raise Rejected("plugin_scope_rejected")
    req_id = frame.get("id")
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
        raise Rejected("plugin_invalid_schema")
    if not session.proxy.enabled:
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": "module_disabled"},
        )
        return

    policy = await _load_bus_bili_policy(bus)
    if not policy.get("allow_dynamic_draft", False):
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_dynamic_draft_disabled",
            },
        )
        return

    drafts = getattr(bus.service, "bili_drafts", None)
    if drafts is None:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_drafts_unavailable",
            },
        )
        return

    body = _extract_frame_body(frame, "text")
    raw_text = body.get("text")
    raw_source = str(body.get("source") or "patrol").strip().lower()
    if raw_source in {"admin", "owner_private", "owner_chat"}:
        raw_source = "plugin"
    raw_images = body.get("images")
    if raw_images is not None and not isinstance(raw_images, list):
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_draft_image_invalid",
            },
        )
        return
    daily_limit = max(1, min(5, int(policy.get("daily_draft_limit", 2))))

    try:
        draft = await drafts.create_draft(
            text=raw_text,
            source=raw_source,
            topic_hint=str(body.get("topic_hint") or ""),
            source_ref=str(body.get("source_ref") or ""),
            images=raw_images,
            budget_lane=PATROL_LANE,
            daily_limit=daily_limit,
            daily_limit_exclude_sources=("admin", "owner_chat"),
        )
    except Rejected as exc:
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": str(exc)},
        )
        return
    except Exception:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_draft_create_failed",
            },
        )
        return

    await bus.send_frame(
        session,
        {"type": "kernel.result", "id": req_id, "ok": True, "result": {"draft": draft}},
    )


async def _send_owner_bili_dm_reply(
    service: Any,
    *,
    owner_uid: str,
    text: str,
    now: float,
) -> None:
    """Optional Bilibili DM reply strictly restricted to verified `owner_bili_uid`."""
    if not MID_RE.fullmatch(owner_uid):
        return
    nt = getattr(service, "node_transport", None)
    if nt is None or not nt.connected():
        return
    watcher = getattr(service, "bili_watcher", None)
    if watcher is None:
        return
    try:
        if hasattr(watcher, "publish_credentials"):
            cookies = await watcher.publish_credentials()
        else:
            cookies = dict(getattr(watcher, "creds", {}) or {})
    except Exception:
        return
    bili_jct = str(cookies.get("bili_jct") or "")
    if not cookies.get("sessdata") or not bili_jct:
        return
    self_mid = ""
    if hasattr(watcher, "_load_account_state_from_store"):
        try:
            acc_state = await watcher._load_account_state_from_store() or {}
            acc = acc_state.get("account")
            if isinstance(acc, dict):
                self_mid = str(acc.get("mid") or "").strip()
        except Exception:
            self_mid = ""
    elif isinstance(getattr(watcher, "account", None), dict):
        self_mid = str(watcher.account.get("mid") or "").strip()
    if not MID_RE.fullmatch(self_mid):
        return
    dm_secrets = list(getattr(service, "secrets", ()) or ())
    for item in configured_secrets(service.s):
        if item and item not in dm_secrets:
            dm_secrets.append(item)
    for cookie_val in cookies.values():
        if isinstance(cookie_val, str) and cookie_val and cookie_val not in dm_secrets:
            dm_secrets.append(cookie_val)
    try:
        short_reply = safe_output(clean_text(text), dm_secrets, limit=240)
    except Rejected:
        return
    if not short_reply:
        return
    dev_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"hakimi-bili-dm-{self_mid}")).upper()
    try:
        await nt.call(
            "bili.request",
            {
                "origin": "vc",
                "method": "POST",
                "path": "/web_im/v1/web_im/send_msg",
                "post": {
                    "msg[sender_uid]": self_mid,
                    "msg[receiver_id]": owner_uid,
                    "msg[receiver_type]": "1",
                    "msg[msg_type]": "1",
                    "msg[msg_status]": "0",
                    "msg[dev_id]": dev_id,
                    "msg[timestamp]": str(int(now)),
                    "msg[content]": json.dumps({"content": short_reply}, ensure_ascii=False),
                    "csrf": bili_jct,
                    "csrf_token": bili_jct,
                },
                "cookies": cookies,
            },
            timeout=20.0,
        )
    except Exception:
        log.info("event=bili_owner_dm_reply_failed")


async def _process_owner_dm_video(
    service: Any,
    *,
    bvid: str,
    page: int,
    title: str,
    seqno: str,
    policy: dict[str, Any],
) -> None:
    sem = getattr(service, "_owner_dm_video_sem", None)
    if sem is None:
        sem = asyncio.Semaphore(1)
        service._owner_dm_video_sem = sem
    async with sem:
        owner_uid = str(policy.get("owner_bili_uid") or "").strip()
        if not policy.get("enable_owner_dm_watch", False) or not MID_RE.fullmatch(owner_uid):
            return
        now = time.time()
        owner_msg = owner_target(
            service.s,
            getattr(service.s, "owner_delivery_platform", "onebot"),
            now,
            f"bili-owner-dm:{bvid}",
        )
        if owner_msg is None:
            log.info("event=bili_owner_dm_video_no_owner_target")
            return
        subject = service.store.subject(owner_msg)
        video_obj: Any = {"bvid": bvid, "title": title, "description": ""}
        bili = getattr(service, "bili", None)
        if bili is not None and hasattr(bili, "video"):
            try:
                video_obj = await bili.video(bvid)
            except Exception:
                pass
        watcher = getattr(service, "bili_watcher", None)
        if watcher is None or not hasattr(watcher, "public_material"):
            return
        pm_fn = watcher.public_material
        try:
            pm_params = inspect.signature(pm_fn).parameters
            if "page" in pm_params:
                material = await pm_fn(video_obj, page=page)
            else:
                material = await pm_fn(video_obj)
        except Exception:
            log.info("event=bili_owner_dm_material_failed")
            return
        if not isinstance(material, dict):
            return
        enriched = {
            **material,
            "page": page,
            "owner_dm_share": True,
        }
        if title and not enriched.get("title"):
            enriched["title"] = title
        watch = getattr(service, "video_watch", None)
        if watch is None or not hasattr(watch, "analyze"):
            return
        try:
            with model_work("bili.owner_dm_video", f"{bvid}:p{page}:{seqno or '0'}"):
                analysis = await watch.analyze(
                    bvid,
                    enriched,
                    subject,
                    PATROL_LANE,
                    message=owner_msg,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.info("event=bili_owner_dm_analyze_failed")
            return
        clean_analysis = filter_reply_links(str(analysis.text or ""), public=False)
        if not clean_analysis:
            return
        page_tag = f" P{page}" if page > 1 else ""
        reaction_text = service.output(
            f"收到你在 B 站发来的视频啦（{bvid}{page_tag}）~\n{clean_analysis}"
        )
        if hasattr(service.store, "save_report"):
            try:
                await service.store.save_report(subject, reaction_text, public=False)
            except Exception:
                pass
        proactive = getattr(service, "proactive", None)
        if (
            proactive is not None
            and getattr(proactive, "configured", False)
            and getattr(proactive, "delivery_enabled", False)
        ):
            dm_key = service.store.vault.digest(
                "bili-owner-dm", bvid, page, seqno or int(now // 300)
            )
            try:
                await proactive.enqueue("patrol", reaction_text, key=dm_key, expires=now + 7200)
            except Rejected:
                pass
        if (
            policy.get("allow_owner_dm_reply") is True
            and policy.get("enable_owner_dm_watch") is True
            and MID_RE.fullmatch(owner_uid)
        ):
            await _send_owner_bili_dm_reply(
                service,
                owner_uid=owner_uid,
                text=clean_analysis,
                now=now,
            )


async def _handle_bili_owner_dm_video(bus: Any, session: Any, frame: dict[str, Any]) -> None:
    if session.plugin_id != "bilibili_surf" or session.proxy is None:
        raise Rejected("plugin_scope_rejected")
    req_id = frame.get("id")
    if req_id is not None and (
        not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128
    ):
        raise Rejected("plugin_invalid_schema")

    async def _reply(ok: bool, *, result: Any = None, error: str | None = None) -> None:
        if not isinstance(req_id, str) or not req_id:
            return
        payload_frame: dict[str, Any] = {"type": "kernel.result", "id": req_id, "ok": ok}
        if ok:
            payload_frame["result"] = result
        else:
            payload_frame["error"] = error or "bili_owner_dm_rejected"
        await bus.send_frame(session, payload_frame)

    if not session.proxy.enabled:
        await _reply(False, error="module_disabled")
        return

    policy = await _load_bus_bili_policy(bus)
    owner_uid = str(policy.get("owner_bili_uid") or "").strip()
    if not policy.get("enable_owner_dm_watch", False) or not MID_RE.fullmatch(owner_uid):
        await _reply(False, error="owner_dm_watch_disabled")
        return

    body = _extract_frame_body(frame, "bvid")
    raw_sender = body.get("sender_uid")
    if raw_sender is not None and str(raw_sender).strip():
        if str(raw_sender).strip() != owner_uid:
            await _reply(False, error="owner_dm_sender_mismatch")
            return

    bvid = str(body.get("bvid") or "").strip()
    if not BVID_RE.fullmatch(bvid):
        await _reply(False, error="invalid_bvid")
        return

    raw_page = body.get("page", 1)
    if isinstance(raw_page, bool) or not isinstance(raw_page, int) or not (1 <= raw_page <= 999):
        page = 1
    else:
        page = raw_page
    title = clean_text(str(body.get("title") or ""))[:150]
    seqno = clean_text(str(body.get("seqno") or ""))[:64]

    seen: dict[str, float] = getattr(bus.service, "_bili_owner_dm_seen", None)
    if seen is None:
        seen = {}
        bus.service._bili_owner_dm_seen = seen
    now = bus.clock()
    for old_k in [k for k, ts in seen.items() if now - ts > _OWNER_DM_SEEN_TTL_SECONDS]:
        seen.pop(old_k, None)
    dedupe_key = f"{bvid}:{page}:{seqno}" if seqno else f"{bvid}:{page}"
    if dedupe_key in seen:
        await _reply(True, result={"accepted": True, "deduped": True, "bvid": bvid, "page": page})
        return
    if len(seen) >= _MAX_OWNER_DM_SEEN:
        seen.pop(next(iter(seen)))
    seen[dedupe_key] = now

    coro = _process_owner_dm_video(
        bus.service,
        bvid=bvid,
        page=page,
        title=title,
        seqno=seqno,
        policy=policy,
    )
    if hasattr(bus.service, "background"):
        bus.service.background(coro)
    else:
        asyncio.create_task(coro)
    await _reply(True, result={"accepted": True, "deduped": False, "bvid": bvid, "page": page})


async def _load_bili_state_fallback(
    bus: Any, _session: Any, state_key: str
) -> StateFallbackOutcome:
    if state_key == "env_defaults":
        return StateFallbackOutcome(
            True,
            {
                **_env_policy_dict(bus.s),
                "bot_timezone": str(getattr(bus.s, "bot_timezone", "Asia/Shanghai")),
                "bilibili_enabled": bool(getattr(bus.s, "bilibili_enabled", True)),
                "bilibili_min_interval_seconds": float(
                    getattr(bus.s, "bilibili_min_interval_seconds", 3.0)
                ),
                "node_bili_delegate_enabled": bool(
                    getattr(bus.s, "node_bili_delegate_enabled", True)
                ),
                "node_bili_fallback_local": bool(getattr(bus.s, "node_bili_fallback_local", True)),
            },
        )

    if state_key == "policy":
        async with bus.store.lock:
            has_admin = await bus.table_exists("admin_config")
            row = (
                await bus.store.one("SELECT payload FROM admin_config WHERE key='bili_account'")
                if has_admin
                else None
            )
        if row is None:
            return StateFallbackOutcome(False, None)
        try:
            saved = bus.store.vault.open("admin:bili_account", row[0])
        except Exception:
            return StateFallbackOutcome(False, error="state_corrupt")
        if not isinstance(saved, dict):
            return StateFallbackOutcome(False, None)
        cleaned = {k: v for k, v in saved.items() if k not in {"times", "jitter_minutes"}}
        return StateFallbackOutcome(True, cleaned)

    if state_key == "credentials":
        async with bus.store.lock:
            has_creds = await bus.table_exists("bili_credentials")
            row = (
                await bus.store.one("SELECT payload FROM bili_credentials WHERE id=1")
                if has_creds
                else None
            )
        if row is not None:
            try:
                saved = bus.store.vault.open("bili-credentials", row[0])
            except Exception:
                return StateFallbackOutcome(False, error="state_corrupt")
            if isinstance(saved, dict):
                creds = {k: str(saved.get(k) or "") for k in CREDENTIAL_KEYS}
                return StateFallbackOutcome(True, {"creds": creds, "source": "sqlite"})
            return StateFallbackOutcome(False, None)

        env_creds = {
            "sessdata": _secret_str(getattr(bus.s, "bili_sessdata", "")),
            "bili_jct": _secret_str(getattr(bus.s, "bili_bili_jct", "")),
            "buvid3": _secret_str(getattr(bus.s, "bili_buvid3", "")),
            "buvid4": _secret_str(getattr(bus.s, "bili_buvid4", "")),
        }
        if any(env_creds.values()):
            return StateFallbackOutcome(True, {"creds": env_creds, "source": "env"})
        return StateFallbackOutcome(False, None)

    if state_key == "account_state":
        async with bus.store.lock:
            has_acc = await bus.table_exists("bili_account_state")
            has_dev = await bus.table_exists("bili_device_state")
            acc_row = (
                await bus.store.one(
                    "SELECT blocked_until, last_error, checked_at, account "
                    "FROM bili_account_state WHERE id=1"
                )
                if has_acc
                else None
            )
            dev_row = (
                await bus.store.one(
                    "SELECT fingerprint, attempted_at, status FROM bili_device_state WHERE id=1"
                )
                if has_dev
                else None
            )
        if acc_row is None and dev_row is None:
            return StateFallbackOutcome(False, None)
        opened_account: Any = None
        if acc_row is not None and acc_row["account"] is not None:
            try:
                opened_account = bus.store.vault.open("bili-account", acc_row["account"])
            except Exception:
                opened_account = None
        return StateFallbackOutcome(
            True,
            {
                "blocked_until": float(acc_row["blocked_until"]) if acc_row else 0.0,
                "last_error": acc_row["last_error"] if acc_row else None,
                "checked_at": (
                    float(acc_row["checked_at"])
                    if acc_row and acc_row["checked_at"] is not None
                    else None
                ),
                "account": opened_account,
                "buvid4_device": (
                    {
                        "fingerprint": str(dev_row["fingerprint"]),
                        "attempted_at": float(dev_row["attempted_at"]),
                        "status": str(dev_row["status"]),
                    }
                    if dev_row is not None
                    else None
                ),
            },
        )

    if state_key == "watched_seed":
        secrets_list = bus.all_secrets()
        async with bus.store.lock:
            has_watched = await bus.table_exists("bili_watched_history")
            has_actions = await bus.table_exists("bili_actions")
            has_runs = await bus.table_exists("bili_patrol_runs")
            watched_rows = (
                await bus.store.all(
                    "SELECT bvid, run_id, status, created, summary "
                    "FROM bili_watched_history "
                    "WHERE status='done' AND summary IS NOT NULL "
                    "ORDER BY created DESC LIMIT 50"
                )
                if has_watched
                else []
            )
            action_rows = (
                await bus.store.all(
                    "SELECT day, bvid, kind, status, created "
                    "FROM bili_actions ORDER BY created DESC LIMIT 100"
                )
                if has_actions
                else []
            )
            run_rows = (
                await bus.store.all(
                    "SELECT id, day, slot, status, created, reason "
                    "FROM bili_patrol_runs ORDER BY created DESC LIMIT 10"
                )
                if has_runs
                else []
            )
            done_actions: dict[str, list[str]] = {}
            if has_actions and watched_rows:
                bvids = [str(r["bvid"]) for r in watched_rows]
                slots = ",".join("?" for _ in bvids)
                done_rows = await bus.store.all(
                    "SELECT bvid, kind FROM bili_actions "
                    f"WHERE status='done' AND bvid IN ({slots})",
                    tuple(bvids),
                )
                for dr in done_rows:
                    done_actions.setdefault(str(dr["bvid"]), []).append(str(dr["kind"]))
        watched_items: list[dict[str, Any]] = []
        for r in watched_rows:
            bvid_val = str(r["bvid"])
            try:
                raw_summary = bus.store.vault.open("bili-learn:" + bvid_val, r["summary"])
                redacted = redact_public_summary(
                    safe_output(str(raw_summary), secrets_list, limit=1200)
                )
            except Exception:
                continue
            watched_items.append(
                {
                    "bvid": bvid_val,
                    "run_id": str(r["run_id"]),
                    "status": str(r["status"]),
                    "created": float(r["created"]),
                    "summary": redacted,
                    "actions": sorted(set(done_actions.get(bvid_val, []))),
                }
            )
        actions_list = [
            {
                "day": str(r["day"]),
                "bvid": str(r["bvid"]),
                "kind": str(r["kind"]),
                "status": str(r["status"]),
                "created": float(r["created"]),
            }
            for r in action_rows
        ]
        runs_list = [
            {
                "id": str(r["id"]),
                "day": str(r["day"]),
                "slot": str(r["slot"]),
                "status": str(r["status"]),
                "created": float(r["created"]),
                "reason": r["reason"],
            }
            for r in run_rows
        ]
        if not watched_items and not actions_list and not runs_list:
            return StateFallbackOutcome(False, None)
        return StateFallbackOutcome(
            True,
            {
                "watched": watched_items,
                "actions": actions_list,
                "runs": runs_list,
            },
        )

    return StateFallbackOutcome(False, None)


async def _bili_on_state_set(bus: Any, _session: Any, state_key: str, value: Any) -> None:
    if state_key != "credentials" or not isinstance(value, dict):
        return
    creds_obj = value.get("creds") if isinstance(value.get("creds"), dict) else value
    cookie_vals = [
        str(creds_obj.get(k) or "")
        for k in CREDENTIAL_KEYS
        if isinstance(creds_obj.get(k), str) and creds_obj.get(k)
    ]
    if cookie_vals:
        existing_extra = tuple(getattr(bus.s, "_runtime_extra_secrets", ()) or ())
        bus.s._runtime_extra_secrets = tuple(dict.fromkeys([*existing_extra, *cookie_vals]))
        svc_secrets = getattr(bus.service, "secrets", None)
        if isinstance(svc_secrets, list):
            for val in cookie_vals:
                if val not in svc_secrets:
                    svc_secrets.append(val)
    bw = getattr(bus.service, "bili_watcher", None)
    if bw is not None and hasattr(bw, "credentials_epoch"):
        bw.credentials_epoch += 1


async def _bili_on_state_delete(bus: Any, _session: Any, state_key: str) -> bool:
    if state_key != "policy":
        return False
    if not await bus.table_exists("admin_config"):
        return False
    cur_legacy = await bus.store.db.execute("DELETE FROM admin_config WHERE key='bili_account'")
    return cur_legacy.rowcount > 0


def build_bili_domain_hook() -> DomainHook:
    """Build the `DomainHook` + `StateFallbackProvider` bundle for `bilibili_surf`."""
    return DomainHook(
        plugin_id="bilibili_surf",
        frame_handlers=(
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


register_bili_plugin_bus_hooks()
