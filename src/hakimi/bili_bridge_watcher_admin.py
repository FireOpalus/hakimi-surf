"""Watcher proxy mixin for offline status, account/credential admin RPCs, and patrol actions."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from hakimi_plugin_sdk.bili_common import CREDENTIAL_KEYS, MID_RE, RANKING_ALLOWED_RIDS

from .bili_bridge_common import (
    _RISK_CODES,
    _RPC_TRANSPORT_ERRORS,
    BILI_BROWSE_KINDS,
    BILI_SEARCH_TYPES,
    _clean_policy_dict,
    _coin_balance_from_account,
    _env_policy_dict,
    _facade_attr,
    _finite_float,
    _is_active_follow,
    _normalize_follow_items,
)
from .security import Rejected, clean_text


class RemoteBiliWatcherAdminMixin:
    """Offline status snapshots, account/credential/QR RPCs, and search/browse/follow/inbox RPCs."""

    async def _pending_drafts_count(self) -> int:
        drafts = getattr(self.svc, "bili_drafts", None)
        if drafts is None or not hasattr(drafts, "pending_count"):
            return 0
        try:
            return int(await drafts.pending_count())
        except Exception:
            return 0

    async def _offline_status_snapshot(self) -> dict[str, Any]:
        env_policy_fn = _facade_attr("_env_policy_dict", _env_policy_dict)
        clean_policy_fn = _facade_attr("_clean_policy_dict", _clean_policy_dict)
        norm_follows_fn = _facade_attr("_normalize_follow_items", _normalize_follow_items)
        coin_bal_fn = _facade_attr("_coin_balance_from_account", _coin_balance_from_account)

        env_policy = env_policy_fn(self.s)
        policy = dict(env_policy)
        policy_source = "env"

        kv_policy = await self._kv_get("policy")
        if isinstance(kv_policy, dict):
            cleaned = {k: v for k, v in kv_policy.items() if k not in {"times", "jitter_minutes"}}
            policy = clean_policy_fn(cleaned, env_policy)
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
                    policy = clean_policy_fn(cleaned, env_policy)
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

        followed_items = norm_follows_fn(await self._kv_get("followed_ups"))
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
            "coin_balance": coin_bal_fn(account_state),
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
        transport_errors = _facade_attr("_RPC_TRANSPORT_ERRORS", _RPC_TRANSPORT_ERRORS)
        proxy = self._online_proxy()
        if proxy is not None:
            try:
                res = await proxy.call_raw_rpc("bili.account.status", {})
            except Rejected as exc:
                if str(exc) in transport_errors:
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
        risk_codes = _facade_attr("_RISK_CODES", _RISK_CODES)
        proxy = self._require_online_proxy(unavailable_code="bilibili_module_unavailable")
        try:
            res = await proxy.call_raw_rpc(
                "bili.account.refresh_cookie", {"force": bool(force)}, timeout=45.0
            )
        except Rejected as exc:
            code = str(exc)
            if code in risk_codes or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in risk_codes))
            raise
        out = dict(res) if isinstance(res, dict) else {}
        if out.get("refreshed"):
            self._cred_update_seq += 1
            self.credentials_epoch += 1
            self.blocked_until = 0.0
            await self._protect_stored_credentials()
        return out

    async def nav(self) -> dict[str, Any]:
        risk_codes = _facade_attr("_RISK_CODES", _RISK_CODES)
        proxy = self._require_online_proxy(
            check_enabled=True, unavailable_code="bilibili_module_unavailable"
        )
        try:
            res = await proxy.call_raw_rpc("bili.account.nav", {}, timeout=30.0)
        except Rejected as exc:
            code = str(exc)
            if code in risk_codes or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in risk_codes))
            raise
        return dict(res) if isinstance(res, dict) else {}

    async def run_once(self, slot: str | None = None) -> dict[str, Any]:
        risk_codes = _facade_attr("_RISK_CODES", _RISK_CODES)
        proxy = self._require_online_proxy(
            check_enabled=True, unavailable_code="bilibili_module_unavailable"
        )
        try:
            res = await proxy.call_raw_rpc("bili.account.run_once", {"slot": slot}, timeout=1500.0)
        except Rejected as exc:
            code = str(exc)
            if code in risk_codes or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in risk_codes))
            raise
        if isinstance(res, dict) and res.get("status") == "failed":
            reason = res.get("reason")
            if reason in risk_codes or reason == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(reason in risk_codes))
        return dict(res) if isinstance(res, dict) else {}

    async def _call_plugin_rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        rpc_timeout: float = 30.0,
        check_enabled: bool = True,
    ) -> Any:
        risk_codes = _facade_attr("_RISK_CODES", _RISK_CODES)
        proxy = self._require_online_proxy(
            check_enabled=check_enabled, unavailable_code="bilibili_module_unavailable"
        )
        try:
            return await proxy.call_raw_rpc(method, params, timeout=rpc_timeout)
        except Rejected as exc:
            code = str(exc)
            if code in risk_codes or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in risk_codes))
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
        transport_errors = _facade_attr("_RPC_TRANSPORT_ERRORS", _RPC_TRANSPORT_ERRORS)
        norm_follows_fn = _facade_attr("_normalize_follow_items", _normalize_follow_items)
        policy = await self.load_effective_policy()
        default_max = int(policy.get("max_auto_follow_total", 20))
        proxy = self._online_proxy()
        if proxy is not None:
            try:
                res = await proxy.call_raw_rpc("bili.follows.list", {}, timeout=15.0)
                if isinstance(res, dict):
                    items = norm_follows_fn(res.get("items"))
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
                if str(exc) not in transport_errors:
                    raise
        items = norm_follows_fn(await self._kv_get("followed_ups"))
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
