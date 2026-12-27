"""Core watcher proxy mixin: session resolution, secrets, KV/legacy store, credentials & guards."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from hakimi_plugin_sdk.bili_common import CREDENTIAL_KEYS, RISK_COOLDOWN_SECONDS

from .bili_bridge_common import (
    _REVOCATION_ERRORS,
    _RISK_CODES,
    _clean_policy_dict,
    _env_policy_dict,
    _facade_attr,
    _finite_float,
    _secret_str,
    _validate_cookie_str,
    log,
)
from .plugin_bus import RemoteModuleProxy, ensure_plugin_kv_state_table
from .security import Rejected, configured_secrets, set_runtime_secret_bucket


class RemoteBiliWatcherCoreMixin:
    """Core lifecycle, KV/legacy persistence, credential protection, and risk/guard helpers."""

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
        cfg_secrets_fn = _facade_attr("configured_secrets", configured_secrets)
        for item in cfg_secrets_fn(self.s):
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
        set_bucket = _facade_attr("set_runtime_secret_bucket", set_runtime_secret_bucket)
        set_bucket(self.s, "bilibili", cookie_vals)
        refresh = getattr(self.svc, "refresh_secrets", None)
        if callable(refresh):
            refresh()
            return
        svc_secrets = getattr(self.svc, "secrets", None)
        if isinstance(svc_secrets, list):
            for val in cookie_vals:
                if val not in svc_secrets:
                    svc_secrets.append(val)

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

    async def _table_exists(self, table_name: str) -> bool:
        row = await self.store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        return row is not None

    async def _kv_get(self, state_key: str, *, missing: Any = None) -> Any | None:
        async with self.store.lock:
            if not await self._table_exists("plugin_kv_state"):
                return missing
            row = await self.store.one(
                "SELECT payload FROM plugin_kv_state WHERE plugin_id=? AND state_key=?",
                ("bilibili_surf", state_key),
            )
        if row is None:
            return missing
        try:
            return self.store.vault.open(f"plugin-kv:bilibili_surf:{state_key}", row[0])
        except Exception:
            return None

    async def _kv_set(self, state_key: str, value: Any) -> None:
        blob = self.store.vault.seal(f"plugin-kv:bilibili_surf:{state_key}", value)
        now = self.clock()
        ensure_kv = _facade_attr("ensure_plugin_kv_state_table", ensure_plugin_kv_state_table)
        async with self.store.transaction():
            await ensure_kv(self.store.db)
            await self.store.db.execute(
                "INSERT INTO plugin_kv_state(plugin_id, state_key, payload, updated) "
                "VALUES (?,?,?,?) "
                "ON CONFLICT(plugin_id, state_key) DO UPDATE SET "
                "payload=excluded.payload, updated=excluded.updated",
                ("bilibili_surf", state_key, blob, now),
            )

    async def _load_credentials_from_store(self) -> tuple[dict[str, str], str]:
        validate_cookie_fn = _facade_attr("_validate_cookie_str", _validate_cookie_str)
        kv_creds = await self._kv_get("credentials")
        if isinstance(kv_creds, dict):
            creds_obj = (
                kv_creds.get("creds") if isinstance(kv_creds.get("creds"), dict) else kv_creds
            )
            creds: dict[str, str] = {}
            for key in CREDENTIAL_KEYS:
                raw_val = str(creds_obj.get(key) or "")
                try:
                    creds[key] = validate_cookie_fn(raw_val)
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
                        creds[key] = validate_cookie_fn(raw_val)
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
                cleaned_env[key] = validate_cookie_fn(raw_val)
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
        cooldown_secs = _facade_attr("RISK_COOLDOWN_SECONDS", RISK_COOLDOWN_SECONDS)
        if default_risk and self.blocked_until <= self.clock():
            self.blocked_until = self.clock() + cooldown_secs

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
        env_policy_fn = _facade_attr("_env_policy_dict", _env_policy_dict)
        clean_policy_fn = _facade_attr("_clean_policy_dict", _clean_policy_dict)
        env_policy = env_policy_fn(self.s)
        kv_policy = await self._kv_get("policy")
        if isinstance(kv_policy, dict):
            cleaned = {k: v for k, v in kv_policy.items() if k not in {"times", "jitter_minutes"}}
            return clean_policy_fn(cleaned, env_policy)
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
                return clean_policy_fn(cleaned, env_policy)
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
        risk_codes = _facade_attr("_RISK_CODES", _RISK_CODES)
        revocation_errors = _facade_attr("_REVOCATION_ERRORS", _REVOCATION_ERRORS)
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
                    if code in risk_codes or code == "bili_account_cooling_down":
                        await self._sync_cooldown_from_store(default_risk=(code in risk_codes))
                        raise
                    if code in revocation_errors:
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
        risk_codes = _facade_attr("_RISK_CODES", _RISK_CODES)
        cooldown_secs = _facade_attr("RISK_COOLDOWN_SECONDS", RISK_COOLDOWN_SECONDS)
        safe_reason = reason if reason in risk_codes else "bili_account_risk"
        self.blocked_until = self.clock() + cooldown_secs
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
