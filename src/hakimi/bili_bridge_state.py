"""PluginBus legacy SQLite state fallback and KV state set/delete hooks for `bilibili_surf`."""

from __future__ import annotations

from typing import Any

from hakimi_plugin_sdk.bili_common import CREDENTIAL_KEYS

from .bili_bridge_common import _env_policy_dict, _facade_attr, _secret_str
from .plugin_bus import StateFallbackOutcome
from .roaming_logger import redact_public_summary
from .security import safe_output


async def _load_bili_state_fallback(
    bus: Any, _session: Any, state_key: str
) -> StateFallbackOutcome:
    if state_key == "env_defaults":
        env_policy_fn = _facade_attr("_env_policy_dict", _env_policy_dict)
        return StateFallbackOutcome(
            True,
            {
                **env_policy_fn(bus.s),
                "supports_patrol_exchange": True,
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

        secret_str_fn = _facade_attr("_secret_str", _secret_str)
        env_creds = {
            "sessdata": secret_str_fn(getattr(bus.s, "bili_sessdata", "")),
            "bili_jct": secret_str_fn(getattr(bus.s, "bili_bili_jct", "")),
            "buvid3": secret_str_fn(getattr(bus.s, "bili_buvid3", "")),
            "buvid4": secret_str_fn(getattr(bus.s, "bili_buvid4", "")),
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
        redact_fn = _facade_attr("redact_public_summary", redact_public_summary)
        safe_out_fn = _facade_attr("safe_output", safe_output)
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
                redacted = redact_fn(safe_out_fn(str(raw_summary), secrets_list, limit=1200))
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
