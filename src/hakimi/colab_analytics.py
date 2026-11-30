"""Analytics, CU trend, warm-pool normalization, and status summaries for ColabComputeHub."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

_DEFAULT_WARM_ALLOWED_GPUS: tuple[str, ...] = ("L4", "T4")
_ACCELERATION_SAMPLE_LIMIT = 200


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _default_warm_pool() -> dict[str, Any]:
    return {
        "enabled": False,
        "allowed_gpus": list(_DEFAULT_WARM_ALLOWED_GPUS),
        "idle_ttl_seconds": 360,
        "max_ttl_seconds": 900,
        "active_count": 0,
    }


def _resolve_session_expires_at(
    item: dict[str, Any],
    *,
    last_used_at: float,
    idle_ttl_seconds: int,
    now: float,
) -> float:
    raw_expires = item.get("expires_at")
    if raw_expires is not None and not isinstance(raw_expires, bool):
        return _safe_float(raw_expires, 0.0)
    if last_used_at > 0.0 and idle_ttl_seconds > 0:
        return last_used_at + float(idle_ttl_seconds)
    rem_fallback = _safe_float(item.get("remaining_ttl_seconds"), 0.0)
    return (now + rem_fallback) if rem_fallback > 0.0 else 0.0


def _normalize_warm_sessions(raw: Any, *, now: float) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        session_name = str(item.get("session_name") or "").strip()
        gpu = str(item.get("gpu") or "").strip().upper()
        if not session_name or not gpu:
            continue
        created_at = _safe_float(item.get("created_at"), 0.0)
        last_used_at = _safe_float(item.get("last_used_at"), created_at)
        idle_ttl_seconds = max(0, _safe_int(item.get("idle_ttl_seconds"), 0))
        expires_at = _resolve_session_expires_at(
            item,
            last_used_at=last_used_at,
            idle_ttl_seconds=idle_ttl_seconds,
            now=now,
        )
        if not math.isfinite(expires_at) or expires_at <= now:
            continue
        out.append(
            {
                "session_name": session_name,
                "gpu": gpu,
                "idle_ttl_seconds": idle_ttl_seconds,
                "remaining_ttl_seconds": max(0, int(round(expires_at - now))),
                "created_at": created_at,
                "last_used_at": last_used_at,
                "expires_at": expires_at,
                "reuse_count": max(0, _safe_int(item.get("reuse_count"), 0)),
                "setup_ready": bool(item.get("setup_ready", False)),
            }
        )
    return out


def _normalize_warm_pool(raw: Any, *, active_count: int) -> dict[str, Any]:
    base = _default_warm_pool()
    base["active_count"] = max(0, int(active_count))
    if not isinstance(raw, dict):
        return base
    if "enabled" in raw:
        base["enabled"] = bool(raw.get("enabled"))
    raw_gpus = raw.get("allowed_gpus")
    if isinstance(raw_gpus, (list, tuple)):
        gpus: list[str] = []
        for g in raw_gpus:
            cleaned = str(g or "").strip().upper()
            if cleaned and cleaned not in gpus:
                gpus.append(cleaned)
        base["allowed_gpus"] = gpus
    if "idle_ttl_seconds" in raw:
        base["idle_ttl_seconds"] = max(0, _safe_int(raw.get("idle_ttl_seconds"), 360))
    if "max_ttl_seconds" in raw:
        base["max_ttl_seconds"] = max(0, _safe_int(raw.get("max_ttl_seconds"), 900))
    return base


def live_warm_sessions(sessions: list[dict[str, Any]], *, now: float) -> list[dict[str, Any]]:
    """Filter unexpired warm sessions and recompute remaining TTL seconds."""
    live: list[dict[str, Any]] = []
    for item in sessions:
        expires_at = _safe_float(item.get("expires_at"), 0.0)
        if not math.isfinite(expires_at) or expires_at <= now:
            continue
        live.append(
            {
                **item,
                "remaining_ttl_seconds": max(0, int(round(expires_at - now))),
            }
        )
    return live


def untracked_sessions(worker: dict[str, Any]) -> int:
    """Compute active Colab sessions not accounted for by the warm pool."""
    raw_untracked = worker.get("untracked_active_sessions")
    if raw_untracked is not None and not isinstance(raw_untracked, bool):
        return max(0, _safe_int(raw_untracked, 0))
    active = max(0, _safe_int(worker.get("active_sessions"), 0))
    warm_count = len(worker.get("warm_sessions") or ())
    return max(0, active - warm_count)


def _first_present(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _accumulate_drive_transfer(counters: dict[str, int], acc: dict[str, Any]) -> None:
    dd_used = _first_present(acc, "drive_direct", "drive_direct_used")
    dd_fallback = _first_present(acc, "drive_direct_fallback", "drive_fallback")
    dd_mode = (
        str(_first_present(acc, "drive_transfer_mode", "transfer_mode", "drive_direct_mode") or "")
        .strip()
        .lower()
    )
    if dd_used is True or dd_mode in {"direct", "drive_direct"}:
        counters["drive_direct_jobs"] += 1
    elif isinstance(dd_used, str):
        norm_dd = dd_used.strip().lower()
        if norm_dd in {"direct", "drive_direct", "hit", "used"}:
            counters["drive_direct_jobs"] += 1
        elif norm_dd in {"fallback", "drive_fallback", "ws_fallback"}:
            counters["drive_direct_fallbacks"] += 1
    if dd_fallback is True or dd_mode in {"fallback", "drive_fallback", "ws_fallback"}:
        counters["drive_direct_fallbacks"] += 1


def _accumulate_warm_and_cache(counters: dict[str, int], acc: dict[str, Any]) -> None:
    warm_val = _first_present(
        acc, "warm_reused", "warm_session_reused", "warm_reuse", "session_reused", "warm_hit"
    )
    session_mode = str(_first_present(acc, "session_mode", "warm_mode") or "").strip().lower()
    if warm_val is True or session_mode in {"warm", "reused", "warm_reuse"}:
        counters["warm_reuse_hits"] += 1
    elif warm_val is False or session_mode in {"cold", "cold_start"}:
        counters["warm_cold_starts"] += 1

    cache_sub = acc.get("cache_status") if isinstance(acc.get("cache_status"), dict) else {}
    for hit_key, miss_key, keys in (
        ("cache_weight_hits", "cache_weight_misses", ("weight_cache_hit", "cache_weight_hit")),
        ("cache_venv_hits", "cache_venv_misses", ("venv_cache_hit", "cache_venv_hit")),
    ):
        val = _first_present(acc, *keys)
        if val is None:
            val = _first_present(cache_sub, *keys)
        if val is True:
            counters[hit_key] += 1
        elif val is False:
            counters[miss_key] += 1


def _accumulate_acceleration(counters: dict[str, int], acc: dict[str, Any]) -> None:
    counters["measured_jobs"] += 1
    _accumulate_drive_transfer(counters, acc)
    _accumulate_warm_and_cache(counters, acc)


def _format_status_state_and_detail(
    *,
    configured: bool,
    enabled: bool,
    active_jobs: int,
    queued_jobs: int,
    last_cu_balance: float | None,
    last_error: str | None,
    warm_sessions: list[dict[str, Any]],
) -> tuple[str, str]:
    if not configured:
        return "unconfigured", "等待配置 Colab Worker 地址与凭证"
    if not enabled:
        return "ready", "已暂停调度（管理开关关闭）"
    if active_jobs > 0:
        return "ready", f"运行中 {active_jobs} 项 · 排队 {queued_jobs} 项"
    if queued_jobs > 0:
        return "ready", f"排队等待 {queued_jobs} 项作业"
    warm_count = len(warm_sessions)
    if warm_count > 0:
        warm_gpus = "/".join(dict.fromkeys(s["gpu"] for s in warm_sessions if s.get("gpu")))
        gpu_label = f" {warm_gpus}" if warm_gpus else ""
        if last_cu_balance is not None:
            return (
                "ready",
                f"热机待命{gpu_label}（{warm_count} 会话） · 余额 {last_cu_balance:.2f} CU",
            )
        return "ready", f"热机待命{gpu_label}（{warm_count} 会话）"
    if last_cu_balance is not None:
        return "ready", f"就绪 · 余额 {last_cu_balance:.2f} CU"
    if last_error:
        return "ready", f"待机 · {last_error}"
    return "ready", "就绪 · 待命调度"


def build_status_summary(
    *,
    configured: bool,
    enabled: bool,
    active_jobs: int,
    queued_jobs: int,
    last_cu_balance: float | None,
    last_error: str | None,
    warm_sessions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build non-blocking operational status summary for SystemModule.status()."""
    state, detail = _format_status_state_and_detail(
        configured=configured,
        enabled=enabled,
        active_jobs=active_jobs,
        queued_jobs=queued_jobs,
        last_cu_balance=last_cu_balance,
        last_error=last_error,
        warm_sessions=warm_sessions,
    )
    return {
        "state": state,
        "detail": detail,
        "configured": configured,
        "active_jobs": active_jobs,
        "queued_jobs": queued_jobs,
        "last_cu_balance": last_cu_balance,
        "last_error": last_error,
        "warm_active_count": len(warm_sessions),
        "warm_sessions": warm_sessions,
    }


async def query_today_usage(store: Any, *, day: str) -> dict[str, Any]:
    """Query daily Colab job count and CU consumption for one local day."""
    async with store.lock:
        row_cnt = await store.one(
            "SELECT COUNT(*) FROM colab_jobs "
            "WHERE day=? AND (status != 'cancelled' OR started_at IS NOT NULL)",
            (day,),
        )
        row_cu = await store.one(
            "SELECT COALESCE(SUM(cu_used), 0.0) FROM colab_jobs WHERE day=?",
            (day,),
        )
    jobs_count = int(row_cnt[0]) if row_cnt and row_cnt[0] is not None else 0
    cu_used = float(row_cu[0]) if row_cu and row_cu[0] is not None else 0.0
    return {
        "jobs_count": jobs_count,
        "cu_used": round(cu_used, 4),
    }


def _build_cu_trend(
    days_30: list[str], trend_rows: list[Any]
) -> tuple[list[dict[str, Any]], list[float]]:
    trend_map: dict[str, Any] = {str(r["day"]): r for r in trend_rows}
    cu_trend: list[dict[str, Any]] = []
    raw_cu_by_day: list[float] = []
    for day_str in days_30:
        row = trend_map.get(day_str)
        if row is None:
            raw_cu_by_day.append(0.0)
            cu_trend.append(
                {
                    "date": day_str,
                    "jobs": 0,
                    "succeeded": 0,
                    "failed": 0,
                    "cancelled": 0,
                    "cu_used": 0.0,
                }
            )
            continue
        raw_cu = float(row["cu_used"] or 0.0)
        raw_cu_by_day.append(raw_cu)
        cu_trend.append(
            {
                "date": day_str,
                "jobs": int(row["jobs"] or 0),
                "succeeded": int(row["succeeded"] or 0),
                "failed": int(row["failed"] or 0),
                "cancelled": int(row["cancelled"] or 0),
                "cu_used": round(raw_cu, 4),
            }
        )
    return cu_trend, raw_cu_by_day


def _build_summary_metrics(
    summary_row: Any, cu_trend: list[dict[str, Any]], raw_cu_by_day: list[float]
) -> dict[str, Any]:
    total_jobs = int(summary_row["total_jobs"] or 0) if summary_row else 0
    succeeded_jobs = int(summary_row["succeeded_jobs"] or 0) if summary_row else 0
    failed_jobs = int(summary_row["failed_jobs"] or 0) if summary_row else 0
    cancelled_jobs = int(summary_row["cancelled_jobs"] or 0) if summary_row else 0
    running_jobs = int(summary_row["running_jobs"] or 0) if summary_row else 0
    queued_jobs = int(summary_row["queued_jobs"] or 0) if summary_row else 0
    total_cu_used = float(summary_row["total_cu_used"] or 0.0) if summary_row else 0.0
    terminal_denom = succeeded_jobs + failed_jobs
    success_rate = round(succeeded_jobs / terminal_denom, 4) if terminal_denom > 0 else None
    return {
        "total_jobs": total_jobs,
        "succeeded_jobs": succeeded_jobs,
        "failed_jobs": failed_jobs,
        "cancelled_jobs": cancelled_jobs,
        "running_jobs": running_jobs,
        "queued_jobs": queued_jobs,
        "success_rate": success_rate,
        "total_cu_used": round(total_cu_used, 4),
        "last_14d_cu_used": round(sum(raw_cu_by_day[-14:]), 4),
        "last_30d_cu_used": round(sum(raw_cu_by_day), 4),
        "last_14d_jobs": sum(item["jobs"] for item in cu_trend[-14:]),
        "last_30d_jobs": sum(item["jobs"] for item in cu_trend),
    }


def _build_gpu_breakdown(gpu_rows: list[Any]) -> list[dict[str, Any]]:
    total_gpu_cu = sum(float(r["cu_used"] or 0.0) for r in gpu_rows)
    out: list[dict[str, Any]] = []
    for row in gpu_rows:
        raw_cu = float(row["cu_used"] or 0.0)
        out.append(
            {
                "gpu": str(row["gpu"] or ""),
                "jobs": int(row["jobs"] or 0),
                "succeeded": int(row["succeeded"] or 0),
                "failed": int(row["failed"] or 0),
                "cu_used": round(raw_cu, 4),
                "cu_share": round(raw_cu / total_gpu_cu, 4) if total_gpu_cu > 0.0 else 0.0,
            }
        )
    return out


def _build_acceleration_counters(
    acc_rows: list[Any],
    open_blob: Callable[[str, str, bytes | None], dict[str, Any] | None],
) -> dict[str, int]:
    counters = {
        "drive_direct_jobs": 0,
        "drive_direct_fallbacks": 0,
        "warm_reuse_hits": 0,
        "warm_cold_starts": 0,
        "cache_weight_hits": 0,
        "cache_weight_misses": 0,
        "cache_venv_hits": 0,
        "cache_venv_misses": 0,
        "measured_jobs": 0,
    }
    for row in acc_rows:
        blob = row["result"]
        if not blob:
            continue
        opened = open_blob(str(row["id"]), "result", blob)
        if not isinstance(opened, dict):
            continue
        acc = opened.get("acceleration")
        if isinstance(acc, dict) and acc:
            _accumulate_acceleration(counters, acc)
    return counters


async def query_analytics_base(
    store: Any,
    *,
    today_date: date,
    open_blob: Callable[[str, str, bytes | None], dict[str, Any] | None],
) -> dict[str, Any]:
    """Query SQLite Colab job history and aggregate 30-day CU, GPU, and acceleration stats."""
    days_30 = [(today_date - timedelta(days=offset)).isoformat() for offset in range(29, -1, -1)]
    start_day, end_day = days_30[0], days_30[-1]

    async with store.lock:
        summary_row = await store.one(
            "SELECT "
            "COUNT(*) AS total_jobs, "
            "COALESCE(SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END), 0) "
            "AS succeeded_jobs, "
            "COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) "
            "AS failed_jobs, "
            "COALESCE(SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END), 0) "
            "AS cancelled_jobs, "
            "COALESCE(SUM(CASE WHEN status IN ('running', 'dispatching') "
            "THEN 1 ELSE 0 END), 0) "
            "AS running_jobs, "
            "COALESCE(SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END), 0) "
            "AS queued_jobs, "
            "COALESCE(SUM(cu_used), 0.0) AS total_cu_used "
            "FROM colab_jobs"
        )
        trend_rows = await store.all(
            "SELECT "
            "day, "
            "COUNT(*) AS jobs, "
            "COALESCE(SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END), 0) "
            "AS succeeded, "
            "COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed, "
            "COALESCE(SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END), 0) "
            "AS cancelled, "
            "COALESCE(SUM(cu_used), 0.0) AS cu_used "
            "FROM colab_jobs "
            "WHERE day >= ? AND day <= ? "
            "GROUP BY day",
            (start_day, end_day),
        )
        gpu_rows = await store.all(
            "SELECT "
            "COALESCE(NULLIF(assigned_gpu, ''), preferred_gpu) AS gpu, "
            "COUNT(*) AS jobs, "
            "COALESCE(SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END), 0) "
            "AS succeeded, "
            "COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed, "
            "COALESCE(SUM(cu_used), 0.0) AS cu_used "
            "FROM colab_jobs "
            "WHERE status != 'cancelled' OR started_at IS NOT NULL "
            "GROUP BY COALESCE(NULLIF(assigned_gpu, ''), preferred_gpu) "
            "ORDER BY cu_used DESC, jobs DESC, gpu ASC"
        )
        acc_rows = await store.all(
            "SELECT id, result FROM colab_jobs "
            "WHERE status NOT IN ('queued', 'dispatching', 'running') "
            "ORDER BY COALESCE(finished_at, updated_at, created_at) DESC, created_at DESC "
            "LIMIT ?",
            (_ACCELERATION_SAMPLE_LIMIT,),
        )

    cu_trend, raw_cu_by_day = _build_cu_trend(days_30, trend_rows)
    return {
        "summary": _build_summary_metrics(summary_row, cu_trend, raw_cu_by_day),
        "cu_trend": cu_trend,
        "gpu_breakdown": _build_gpu_breakdown(gpu_rows),
        "counters": _build_acceleration_counters(acc_rows, open_blob),
    }


def assemble_analytics(
    base: dict[str, Any],
    warm_sessions: list[dict[str, Any]],
    warm_pool: dict[str, Any],
) -> dict[str, Any]:
    """Merge cached SQLite analytics base with live warm-pool state into a fresh payload."""
    acceleration_stats = {
        "warm_pool_enabled": bool(warm_pool.get("enabled", False)),
        "warm_allowed_gpus": list(warm_pool.get("allowed_gpus", list(_DEFAULT_WARM_ALLOWED_GPUS))),
        "warm_idle_ttl_seconds": int(warm_pool.get("idle_ttl_seconds", 360)),
        "warm_max_ttl_seconds": int(warm_pool.get("max_ttl_seconds", 900)),
        "warm_active_count": len(warm_sessions),
        **base["counters"],
    }
    return {
        "summary": dict(base["summary"]),
        "cu_trend": [dict(item) for item in base["cu_trend"]],
        "gpu_breakdown": [dict(item) for item in base["gpu_breakdown"]],
        "warm_sessions": [dict(item) for item in warm_sessions],
        "acceleration_stats": acceleration_stats,
    }
