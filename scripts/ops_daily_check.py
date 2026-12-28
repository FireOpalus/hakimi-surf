#!/usr/bin/env python3
"""Read-only daily operations health check for hakimi-surf on DX4600.

Connects from Mac to DX4600 (with automatic fast fallback: DX4600 ->
dx4600-tailscale -> DX4600-remote)
via a SINGLE batched read-only SSH command, inspects container health and
non-sensitive SQLite aggregates (`mode=ro`, `PRAGMA query_only=ON`), and
renders a concise Markdown or JSON ops report.

Zero third-party dependencies (Python 3.9+ stdlib only).
NEVER prints secrets, tokens, cookies, Fernet payloads, or raw chat text.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_HOSTS: tuple[str, ...] = ("DX4600", "dx4600-tailscale", "DX4600-remote")
DEFAULT_CONNECT_TIMEOUT = 3
DEFAULT_COMMAND_TIMEOUT = 25
DEFAULT_DAILY_COST_THRESHOLD = 3.50
DEFAULT_MC_COST_THRESHOLD = 1.50
MICRODOLLARS_PER_USD = 1_000_000.0

_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,80}$")
_UNHEALTHY_STATUS_RE = re.compile(
    r"\b(?:unhealthy|restarting|exited|dead|paused|created)\b",
    re.IGNORECASE,
)

# Core runtime containers expected on DX4600 (logical label, regex matching container name).
CORE_CONTAINERS: tuple[tuple[str, str], ...] = (
    ("hakimi-bot", r"^(?:hakimi-surf-)?hakimi-bot(?:-\d+)?$"),
    ("hakimi-admin", r"^(?:hakimi-surf-)?hakimi-admin(?:-\d+)?$"),
    ("hakimi-voice-gateway", r"^(?:hakimi-surf-)?hakimi-voice-gateway(?:-\d+)?$"),
    ("hakimi-plugin-minecraft", r"^(?:hakimi-surf-)?hakimi-plugin-minecraft(?:-\d+)?$"),
    ("hakimi-plugin-bilibili", r"^(?:hakimi-surf-)?hakimi-plugin-bilibili(?:_surf)?(?:-\d+)?$"),
    ("hakimi-plugin-telegram", r"^(?:hakimi-surf-)?hakimi-plugin-telegram(?:-\d+)?$"),
    ("hakimi-plugin-hands", r"^(?:hakimi-surf-)?hakimi-plugin-hands(?:-\d+)?$"),
    ("hakimi-plugin-web-tools", r"^(?:hakimi-surf-)?hakimi-plugin-web-tools(?:-\d+)?$"),
    ("hakimi-plugin-doc-render", r"^(?:hakimi-surf-)?hakimi-plugin-doc-render(?:-\d+)?$"),
    ("hakimi-plugin-weather", r"^(?:hakimi-surf-)?hakimi-plugin-weather(?:-\d+)?$"),
    ("hakimi-plugin-song-finder", r"^(?:hakimi-song-finder-)?hakimi-plugin-song-finder(?:-\d+)?$"),
    ("hermes-agent", r"^hermes-agent(?:-\d+)?$"),
    ("hakimi-netgw", r"^(?:hakimi-surf-)?hakimi-netgw(?:-\d+)?$"),
    ("hakimi-kr-bridge", r"^(?:hakimi-surf-)?hakimi-kr-bridge(?:-\d+)?$"),
    ("hakimi-egress", r"^(?:hakimi-surf-)?hakimi-egress(?:-\d+)?$"),
    ("hakimi-node-agent", r"^(?:hakimi-node-agent-)?hakimi-node-agent(?:-\d+)?$"),
    ("hakimi-mc-agent", r"^(?:hakimi-node-agent-)?hakimi-mc-agent(?:-\d+)?$"),
    ("hakimi-napcat", r"^hakimi-napcat(?:-[a-z0-9-]+)?$"),
)

_BLOCK_AUDIT_CODES = frozenset(
    {
        "prompt_injection",
        "content_blocked",
        "upstream_safety_rejected",
        "upstream_media_rejected",
        "invalid_decision",
        "bilibili_http_403",
        "patrol_source_unavailable",
    }
)

# Embedded strictly read-only SQLite collector executed inside hakimi-bot container.
# Reads ONLY aggregate counts, timestamps, status enums, and token/cost totals.
# NEVER reads encrypted BLOB columns (`payload`, `body_blob`) or secret/chat tables.
_REMOTE_SQLITE_COLLECTOR = r"""
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:/-]{1,80}$")


def safe_str(val, fallback="redacted"):
    if val is None:
        return ""
    text = str(val).strip()
    if not text:
        return ""
    return text if SAFE_TOKEN.fullmatch(text) else fallback


def fmt_ts(ts):
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=TZ).isoformat(timespec="seconds")
    except Exception:
        return None


now_ts = time.time()
now_dt = datetime.fromtimestamp(now_ts, tz=TZ)
today = now_dt.strftime("%Y-%m-%d")
yesterday = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")
seven_days_start = (now_dt - timedelta(days=7)).strftime("%Y-%m-%d")
day_24h_ago = now_ts - 86400.0
day_7d_ago = now_ts - 7.0 * 86400.0
next_24h = now_ts + 86400.0

conn = sqlite3.connect("file:/app/data/hakimi.sqlite3?mode=ro", uri=True, timeout=5.0)
conn.execute("PRAGMA query_only = ON")
cur = conn.cursor()

tables = {
    r[0]
    for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
}

out = {
    "collected_at": now_dt.isoformat(timespec="seconds"),
    "today": today,
    "yesterday": yesterday,
    "seven_days_start": seven_days_start,
    "tables_present": {
        name: (name in tables)
        for name in (
            "ledger",
            "ledger_work",
            "ledger_usage",
            "decision_audit",
            "audit_events",
            "daily_metrics",
            "bili_patrol_runs",
            "event_ledger",
            "automation_inbox_receipts",
            "roaming_summaries",
            "bili_dynamic_drafts",
        )
    },
    "costs": {
        "daily": [],
        "yesterday_breakdown": [],
        "seven_day_breakdown": [],
    },
    "decision_audit": {
        "count_24h": 0,
        "count_7d": 0,
        "total_retained": 0,
        "latest_at": None,
        "audit_events_24h": [],
        "audit_events_7d": [],
        "daily_metrics_yesterday": [],
    },
    "bili_patrol_runs": {
        "recent": [],
        "status_counts_7d": {},
        "plugin_bili_7d_calls": 0,
        "plugin_bili_7d_amount_micro": 0,
        "plugin_bili_last_day": None,
    },
    "event_ledger": {
        "pending_by_type": [],
        "expired_7d_by_type": [],
        "highlights": {
            "owner_commitment": {"pending": 0, "expiring_24h": 0, "expired_7d": 0},
            "mc_build_plan": {"pending": 0, "expiring_24h": 0, "expired_7d": 0},
        },
    },
    "automation_bridge": {
        "receipts_table_exists": "automation_inbox_receipts" in tables,
        "receipts_by_kind_status": [],
        "receipts_24h_by_status": {},
        "recent_receipts": [],
        "roaming_summaries_last_5": [],
        "bili_dynamic_drafts": {
            "by_status_source": [],
            "pending_approval": 0,
            "created_7d": 0,
        },
    },
}

if {"ledger", "ledger_work", "ledger_usage"}.issubset(tables):
    daily_rows = cur.execute(
        '''
        SELECT
            l.day,
            COUNT(*) AS calls,
            SUM(CASE WHEN l.status = 'settled' THEN 1 ELSE 0 END) AS settled_calls,
            SUM(CASE WHEN l.status = 'unknown' THEN 1 ELSE 0 END) AS unknown_calls,
            COALESCE(SUM(l.amount), 0) AS amount_micro,
            COALESCE(SUM(u.estimated_amount), 0) AS estimated_micro,
            COALESCE(SUM(u.input_tokens), 0) AS input_tokens,
            COALESCE(SUM(u.output_tokens), 0) AS output_tokens,
            COALESCE(SUM(u.cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(u.thought_tokens), 0) AS thought_tokens,
            COALESCE(
                SUM(CASE WHEN w.root_kind = 'mc.play' THEN l.amount ELSE 0 END),
                0
            ) AS mc_play_micro,
            SUM(CASE WHEN w.root_kind = 'mc.play' THEN 1 ELSE 0 END) AS mc_play_calls
        FROM ledger l
        LEFT JOIN ledger_work w ON l.id = w.id
        LEFT JOIN ledger_usage u ON l.id = u.id
        WHERE l.day >= ?
        GROUP BY l.day
        ORDER BY l.day DESC
        ''',
        (seven_days_start,),
    ).fetchall()
    out["costs"]["daily"] = [
        {
            "day": r[0],
            "calls": int(r[1] or 0),
            "settled_calls": int(r[2] or 0),
            "unknown_calls": int(r[3] or 0),
            "amount_micro": int(r[4] or 0),
            "estimated_micro": int(r[5] or 0),
            "input_tokens": int(r[6] or 0),
            "output_tokens": int(r[7] or 0),
            "cached_tokens": int(r[8] or 0),
            "thought_tokens": int(r[9] or 0),
            "mc_play_micro": int(r[10] or 0),
            "mc_play_calls": int(r[11] or 0),
        }
        for r in daily_rows
    ]

    y_rows = cur.execute(
        '''
        SELECT
            l.lane,
            COALESCE(w.root_kind, '(none)') AS root_kind,
            COUNT(*) AS calls,
            COALESCE(SUM(l.amount), 0) AS amount_micro,
            COALESCE(SUM(u.input_tokens), 0) AS input_tokens,
            COALESCE(SUM(u.output_tokens), 0) AS output_tokens,
            COALESCE(SUM(u.cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(u.thought_tokens), 0) AS thought_tokens
        FROM ledger l
        LEFT JOIN ledger_work w ON l.id = w.id
        LEFT JOIN ledger_usage u ON l.id = u.id
        WHERE l.day = ?
        GROUP BY l.lane, COALESCE(w.root_kind, '(none)')
        ORDER BY amount_micro DESC, calls DESC
        LIMIT 20
        ''',
        (yesterday,),
    ).fetchall()
    out["costs"]["yesterday_breakdown"] = [
        {
            "lane": safe_str(r[0], "unknown"),
            "root_kind": safe_str(r[1], "(other)"),
            "calls": int(r[2] or 0),
            "amount_micro": int(r[3] or 0),
            "input_tokens": int(r[4] or 0),
            "output_tokens": int(r[5] or 0),
            "cached_tokens": int(r[6] or 0),
            "thought_tokens": int(r[7] or 0),
        }
        for r in y_rows
    ]

    w_rows = cur.execute(
        '''
        SELECT
            l.lane,
            COALESCE(w.root_kind, '(none)') AS root_kind,
            COUNT(*) AS calls,
            COALESCE(SUM(l.amount), 0) AS amount_micro,
            COALESCE(SUM(u.input_tokens), 0) AS input_tokens,
            COALESCE(SUM(u.output_tokens), 0) AS output_tokens,
            COALESCE(SUM(u.cached_tokens), 0) AS cached_tokens
        FROM ledger l
        LEFT JOIN ledger_work w ON l.id = w.id
        LEFT JOIN ledger_usage u ON l.id = u.id
        WHERE l.day >= ? AND l.day <= ?
        GROUP BY l.lane, COALESCE(w.root_kind, '(none)')
        ORDER BY amount_micro DESC, calls DESC
        LIMIT 20
        ''',
        (seven_days_start, yesterday),
    ).fetchall()
    out["costs"]["seven_day_breakdown"] = [
        {
            "lane": safe_str(r[0], "unknown"),
            "root_kind": safe_str(r[1], "(other)"),
            "calls": int(r[2] or 0),
            "amount_micro": int(r[3] or 0),
            "input_tokens": int(r[4] or 0),
            "output_tokens": int(r[5] or 0),
            "cached_tokens": int(r[6] or 0),
        }
        for r in w_rows
    ]

    bili_plug = cur.execute(
        '''
        SELECT COUNT(*), COALESCE(SUM(l.amount), 0), MAX(l.day)
        FROM ledger l
        JOIN ledger_work w ON l.id = w.id
        WHERE l.day >= ? AND w.root_kind LIKE '%bili%'
        ''',
        (seven_days_start,),
    ).fetchone()
    if bili_plug:
        out["bili_patrol_runs"]["plugin_bili_7d_calls"] = int(bili_plug[0] or 0)
        out["bili_patrol_runs"]["plugin_bili_7d_amount_micro"] = int(bili_plug[1] or 0)
        out["bili_patrol_runs"]["plugin_bili_last_day"] = bili_plug[2]

if "decision_audit" in tables:
    da = cur.execute(
        '''
        SELECT
            SUM(CASE WHEN at >= ? THEN 1 ELSE 0 END),
            SUM(CASE WHEN at >= ? THEN 1 ELSE 0 END),
            COUNT(*),
            MAX(at)
        FROM decision_audit
        ''',
        (day_24h_ago, day_7d_ago),
    ).fetchone()
    if da:
        out["decision_audit"]["count_24h"] = int(da[0] or 0)
        out["decision_audit"]["count_7d"] = int(da[1] or 0)
        out["decision_audit"]["total_retained"] = int(da[2] or 0)
        out["decision_audit"]["latest_at"] = fmt_ts(da[3])

if "audit_events" in tables:
    ae24 = cur.execute(
        '''
        SELECT code, source, COUNT(*)
        FROM audit_events
        WHERE at >= ?
        GROUP BY code, source
        ORDER BY COUNT(*) DESC
        LIMIT 20
        ''',
        (day_24h_ago,),
    ).fetchall()
    out["decision_audit"]["audit_events_24h"] = [
        {"code": safe_str(r[0]), "source": safe_str(r[1]), "count": int(r[2] or 0)}
        for r in ae24
    ]
    ae7 = cur.execute(
        '''
        SELECT code, source, COUNT(*)
        FROM audit_events
        WHERE at >= ?
        GROUP BY code, source
        ORDER BY COUNT(*) DESC
        LIMIT 20
        ''',
        (day_7d_ago,),
    ).fetchall()
    out["decision_audit"]["audit_events_7d"] = [
        {"code": safe_str(r[0]), "source": safe_str(r[1]), "count": int(r[2] or 0)}
        for r in ae7
    ]

if "daily_metrics" in tables:
    dm_y = cur.execute(
        '''
        SELECT code, source, SUM(n)
        FROM daily_metrics
        WHERE day = ?
        GROUP BY code, source
        ORDER BY SUM(n) DESC
        LIMIT 20
        ''',
        (yesterday,),
    ).fetchall()
    out["decision_audit"]["daily_metrics_yesterday"] = [
        {"code": safe_str(r[0]), "source": safe_str(r[1]), "count": int(r[2] or 0)}
        for r in dm_y
    ]

if "bili_patrol_runs" in tables:
    bp_recent = cur.execute(
        '''
        SELECT day, slot, status, reason, created
        FROM bili_patrol_runs
        ORDER BY created DESC
        LIMIT 10
        '''
    ).fetchall()
    out["bili_patrol_runs"]["recent"] = [
        {
            "day": str(r[0] or ""),
            "slot": safe_str(r[1], "slot"),
            "status": safe_str(r[2], "unknown"),
            "reason": safe_str(r[3], "redacted"),
            "created_at": fmt_ts(r[4]),
        }
        for r in bp_recent
    ]
    bp_7d = cur.execute(
        '''
        SELECT status, COUNT(*)
        FROM bili_patrol_runs
        WHERE day >= ?
        GROUP BY status
        ''',
        (seven_days_start,),
    ).fetchall()
    out["bili_patrol_runs"]["status_counts_7d"] = {
        safe_str(r[0], "unknown"): int(r[1] or 0) for r in bp_7d
    }

if "event_ledger" in tables:
    el_pending = cur.execute(
        '''
        SELECT
            source_module,
            event_type,
            visibility,
            COUNT(*) AS cnt,
            SUM(CASE WHEN expires_at <= ? THEN 1 ELSE 0 END) AS expiring_24h
        FROM event_ledger
        WHERE status = 'pending'
        GROUP BY source_module, event_type, visibility
        ORDER BY cnt DESC, source_module, event_type
        ''',
        (next_24h,),
    ).fetchall()
    out["event_ledger"]["pending_by_type"] = [
        {
            "source_module": safe_str(r[0]),
            "event_type": safe_str(r[1]),
            "visibility": safe_str(r[2]),
            "count": int(r[3] or 0),
            "expiring_24h": int(r[4] or 0),
        }
        for r in el_pending
    ]

    el_expired = cur.execute(
        '''
        SELECT
            source_module,
            event_type,
            visibility,
            COUNT(*) AS cnt
        FROM event_ledger
        WHERE status = 'expired' AND updated_at >= ?
        GROUP BY source_module, event_type, visibility
        ORDER BY cnt DESC, source_module, event_type
        ''',
        (day_7d_ago,),
    ).fetchall()
    out["event_ledger"]["expired_7d_by_type"] = [
        {
            "source_module": safe_str(r[0]),
            "event_type": safe_str(r[1]),
            "visibility": safe_str(r[2]),
            "count": int(r[3] or 0),
        }
        for r in el_expired
    ]

    for row in out["event_ledger"]["pending_by_type"]:
        et = row["event_type"]
        if et in out["event_ledger"]["highlights"]:
            out["event_ledger"]["highlights"][et]["pending"] += row["count"]
            out["event_ledger"]["highlights"][et]["expiring_24h"] += row["expiring_24h"]
    for row in out["event_ledger"]["expired_7d_by_type"]:
        et = row["event_type"]
        if et in out["event_ledger"]["highlights"]:
            out["event_ledger"]["highlights"][et]["expired_7d"] += row["count"]

if "automation_inbox_receipts" in tables:
    rec_rows = cur.execute(
        '''
        SELECT kind, status, COUNT(*)
        FROM automation_inbox_receipts
        GROUP BY kind, status
        ORDER BY kind, status
        '''
    ).fetchall()
    out["automation_bridge"]["receipts_by_kind_status"] = [
        {"kind": safe_str(r[0]), "status": safe_str(r[1]), "count": int(r[2] or 0)}
        for r in rec_rows
    ]
    rec_24h = cur.execute(
        '''
        SELECT status, COUNT(*)
        FROM automation_inbox_receipts
        WHERE processed_at >= ?
        GROUP BY status
        ''',
        (day_24h_ago,),
    ).fetchall()
    out["automation_bridge"]["receipts_24h_by_status"] = {
        safe_str(r[0]): int(r[1] or 0) for r in rec_24h
    }
    rec_recent = cur.execute(
        '''
        SELECT kind, status, processed_at
        FROM automation_inbox_receipts
        ORDER BY processed_at DESC
        LIMIT 8
        '''
    ).fetchall()
    out["automation_bridge"]["recent_receipts"] = [
        {"kind": safe_str(r[0]), "status": safe_str(r[1]), "processed_at": fmt_ts(r[2])}
        for r in rec_recent
    ]

if "roaming_summaries" in tables:
    rs_rows = cur.execute(
        '''
        SELECT day, status, created
        FROM roaming_summaries
        ORDER BY day DESC
        LIMIT 5
        '''
    ).fetchall()
    out["automation_bridge"]["roaming_summaries_last_5"] = [
        {"day": str(r[0] or ""), "status": safe_str(r[1]), "created_at": fmt_ts(r[2])}
        for r in rs_rows
    ]

if "bili_dynamic_drafts" in tables:
    bd_rows = cur.execute(
        '''
        SELECT status, source, COUNT(*)
        FROM bili_dynamic_drafts
        GROUP BY status, source
        ORDER BY COUNT(*) DESC
        '''
    ).fetchall()
    out["automation_bridge"]["bili_dynamic_drafts"]["by_status_source"] = [
        {"status": safe_str(r[0]), "source": safe_str(r[1]), "count": int(r[2] or 0)}
        for r in bd_rows
    ]
    pending_cnt = cur.execute(
        "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE status = 'pending_approval'"
    ).fetchone()
    created_7d = cur.execute(
        "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE created_at >= ?",
        (day_7d_ago,),
    ).fetchone()
    out["automation_bridge"]["bili_dynamic_drafts"]["pending_approval"] = int(
        (pending_cnt[0] if pending_cnt else 0) or 0
    )
    out["automation_bridge"]["bili_dynamic_drafts"]["created_7d"] = int(
        (created_7d[0] if created_7d else 0) or 0
    )

conn.close()
print(json.dumps(out, ensure_ascii=False))
"""


def _validate_host(host: str) -> str:
    cleaned = host.strip()
    if not cleaned or not _HOST_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid SSH host: {host!r}")
    return cleaned


def build_remote_shell_command() -> str:
    """Build the single batched read-only shell command run over SSH."""
    collector_b64 = base64.b64encode(_REMOTE_SQLITE_COLLECTOR.encode("utf-8")).decode("ascii")
    return (
        "set -u\n"
        "printf '___OPS_HOST___\\n'\n"
        "hostname 2>/dev/null || echo unknown\n"
        'DOCKER_OUT="$(docker ps -a --format '
        "'{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Image}}' 2>&1)\"\n"
        "DOCKER_RC=$?\n"
        "printf '___OPS_DOCKER_RC___\\n%s\\n' \"$DOCKER_RC\"\n"
        "printf '___OPS_DOCKER_PS___\\n%s\\n' \"$DOCKER_OUT\"\n"
        "BOT_CONTAINER=\"$(printf '%s\\n' \"$DOCKER_OUT\" | awk -F'\\t' "
        '\'$2=="running" && ($1=="hakimi-bot" || $1 ~ /^hakimi-surf-hakimi-bot-[0-9]+$/ '
        "|| $1 ~ /^hakimi-bot-[0-9]+$/) {print $1; exit}')\"\n"
        "printf '___OPS_BOT_CONTAINER___\\n%s\\n' \"$BOT_CONTAINER\"\n"
        'if [ "$DOCKER_RC" -eq 0 ] && [ -n "$BOT_CONTAINER" ]; then\n'
        "  printf '___OPS_SQLITE_JSON___\\n'\n"
        f"  printf '%s' '{collector_b64}' | docker exec -i \"$BOT_CONTAINER\" "
        'python3 -c "import base64,sys; '
        "exec(compile(base64.b64decode(sys.stdin.read()), '<ops_ro>', 'exec'))\" 2>&1\n"
        "  SQLITE_RC=$?\n"
        "else\n"
        "  printf '___OPS_SQLITE_JSON___\\n'\n"
        "  SQLITE_RC=2\n"
        "fi\n"
        "printf '\\n___OPS_SQLITE_RC___\\n%s\\n' \"$SQLITE_RC\"\n"
    )


def parse_remote_output(stdout: str) -> dict[str, Any]:
    """Parse the delimited output from the single batched SSH command."""
    markers = (
        "___OPS_HOST___",
        "___OPS_DOCKER_RC___",
        "___OPS_DOCKER_PS___",
        "___OPS_BOT_CONTAINER___",
        "___OPS_SQLITE_JSON___",
        "___OPS_SQLITE_RC___",
    )
    sections: dict[str, list[str]] = {m: [] for m in markers}
    current: str | None = None
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped in sections:
            current = stripped
            continue
        if current is not None:
            sections[current].append(line)

    hostname = "\n".join(sections["___OPS_HOST___"]).strip() or "unknown"
    docker_rc_str = "\n".join(sections["___OPS_DOCKER_RC___"]).strip()
    docker_rc = int(docker_rc_str) if docker_rc_str.lstrip("-").isdigit() else -1
    bot_container = "\n".join(sections["___OPS_BOT_CONTAINER___"]).strip()
    sqlite_rc_str = "\n".join(sections["___OPS_SQLITE_RC___"]).strip()
    sqlite_rc = int(sqlite_rc_str) if sqlite_rc_str.lstrip("-").isdigit() else -1

    containers: list[dict[str, str]] = []
    if docker_rc == 0:
        for line in sections["___OPS_DOCKER_PS___"]:
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            name = parts[0].strip()
            if not (name.startswith("hakimi-") or name == "hermes-agent"):
                continue
            containers.append(
                {
                    "name": name,
                    "state": parts[1].strip().lower(),
                    "status": parts[2].strip(),
                    "image": parts[3].strip() if len(parts) > 3 else "",
                }
            )

    sqlite_raw = "\n".join(sections["___OPS_SQLITE_JSON___"]).strip()
    sqlite_data: dict[str, Any] | None = None
    sqlite_error: str | None = None
    if sqlite_rc == 0 and sqlite_raw:
        try:
            parsed = json.loads(sqlite_raw)
            if isinstance(parsed, dict):
                sqlite_data = parsed
            else:
                sqlite_error = "sqlite_collector_non_dict"
        except json.JSONDecodeError as exc:
            sqlite_error = f"sqlite_json_parse_error: {exc.msg}"
    elif not bot_container:
        sqlite_error = "hakimi-bot container not running"
    else:
        first_line = sqlite_raw.splitlines()[0][:160] if sqlite_raw else f"rc={sqlite_rc}"
        sqlite_error = f"sqlite_collector_failed ({first_line})"

    return {
        "hostname": hostname,
        "docker_rc": docker_rc,
        "bot_container": bot_container,
        "containers": containers,
        "sqlite_rc": sqlite_rc,
        "sqlite_data": sqlite_data,
        "sqlite_error": sqlite_error,
    }


def collect_remote_snapshot(
    *,
    hosts: tuple[str, ...] = DEFAULT_HOSTS,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
    command_timeout: int = DEFAULT_COMMAND_TIMEOUT,
) -> tuple[str, dict[str, Any], list[dict[str, str]]]:
    """Run one batched read-only SSH command with automatic host fallback."""
    remote_cmd = build_remote_shell_command()
    attempts: list[dict[str, str]] = []

    for raw_host in hosts:
        host = _validate_host(raw_host)
        cmd = [
            "ssh",
            "-o",
            f"ConnectTimeout={int(connect_timeout)}",
            "-o",
            "BatchMode=yes",
            "-o",
            "ServerAliveInterval=5",
            "-o",
            "ServerAliveCountMax=2",
            host,
            remote_cmd,
        ]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(int(command_timeout), int(connect_timeout) + 2),
                check=False,
            )
        except subprocess.TimeoutExpired:
            attempts.append({"host": host, "error": "timeout"})
            continue
        except OSError as exc:
            attempts.append({"host": host, "error": f"os_error: {exc.strerror or exc}"})
            continue

        if res.returncode == 0 and "___OPS_HOST___" in res.stdout:
            return host, parse_remote_output(res.stdout), attempts

        err_summary = (res.stderr or "").strip().splitlines()
        reason = err_summary[-1][:140] if err_summary else f"exit_code={res.returncode}"
        attempts.append({"host": host, "error": reason})

    detail = "; ".join(f"{a['host']}: {a['error']}" for a in attempts)
    raise RuntimeError(f"SSH collection failed for all hosts ({detail})")


def _usd(micro: int) -> float:
    return round(float(micro) / MICRODOLLARS_PER_USD, 4)


def _ratio(part: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(float(part) / float(total), 4)


def _is_container_unhealthy(container: dict[str, str]) -> bool:
    state = (container.get("state") or "").lower()
    status = container.get("status") or ""
    if state != "running":
        return True
    return bool(_UNHEALTHY_STATUS_RE.search(status))


def analyze_snapshot(
    ssh_host: str,
    raw: dict[str, Any],
    attempts: list[dict[str, str]],
    *,
    daily_cost_threshold: float = DEFAULT_DAILY_COST_THRESHOLD,
    mc_cost_threshold: float = DEFAULT_MC_COST_THRESHOLD,
) -> dict[str, Any]:
    """Compute structured metrics and anomaly flags from raw SSH snapshot."""
    anomalies: list[dict[str, str]] = []

    def add_anomaly(severity: str, code: str, message: str) -> None:
        anomalies.append({"severity": severity, "code": code, "message": message})

    # 1. Container health
    containers: list[dict[str, str]] = list(raw.get("containers") or [])
    unhealthy = [c for c in containers if _is_container_unhealthy(c)]
    running_count = sum(1 for c in containers if c.get("state") == "running")

    missing_core: list[str] = []
    if raw.get("docker_rc") != 0:
        add_anomaly("critical", "docker_ps_failed", f"docker ps failed (rc={raw.get('docker_rc')})")
    else:
        names = [c["name"] for c in containers]
        for label, pattern in CORE_CONTAINERS:
            rx = re.compile(pattern)
            if not any(rx.search(n) for n in names):
                missing_core.append(label)
        for c in unhealthy:
            add_anomaly(
                "critical",
                "container_unhealthy",
                f"Container {c['name']} is {c.get('state')} ({c.get('status')})",
            )
        if missing_core:
            add_anomaly(
                "critical",
                "core_container_missing",
                f"Missing core container(s): {', '.join(missing_core)}",
            )

    sqlite_data = raw.get("sqlite_data")
    if not isinstance(sqlite_data, dict):
        add_anomaly(
            "critical",
            "sqlite_unavailable",
            f"SQLite read-only inspection failed: {raw.get('sqlite_error') or 'unknown error'}",
        )
        return {
            "meta": {
                "ssh_host": ssh_host,
                "remote_hostname": raw.get("hostname", "unknown"),
                "bot_container": raw.get("bot_container", ""),
                "fallback_attempts": attempts,
                "generated_at": datetime.now(tz=SHANGHAI_TZ).isoformat(timespec="seconds"),
            },
            "status": "critical",
            "anomalies": anomalies,
            "containers": {
                "total": len(containers),
                "running": running_count,
                "unhealthy": unhealthy,
                "missing_core": missing_core,
                "items": containers,
            },
            "sqlite_error": raw.get("sqlite_error"),
        }

    today = str(sqlite_data.get("today") or "")
    yesterday = str(sqlite_data.get("yesterday") or "")
    costs_raw = sqlite_data.get("costs") or {}
    daily_list = list(costs_raw.get("daily") or [])
    daily_by_day = {str(d["day"]): d for d in daily_list}

    today_row = daily_by_day.get(today)
    yesterday_row = daily_by_day.get(yesterday)
    completed_7d = [d for d in daily_list if str(d["day"]) != today][:7]
    prior_6d = [d for d in completed_7d if str(d["day"]) != yesterday][:6]

    def enrich_day(d: dict[str, Any] | None, fallback_day: str = "") -> dict[str, Any]:
        if not d:
            return {
                "day": fallback_day,
                "calls": 0,
                "settled_calls": 0,
                "unknown_calls": 0,
                "cost_usd": 0.0,
                "estimated_usd": 0.0,
                "mc_play_usd": 0.0,
                "mc_play_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "thought_tokens": 0,
                "cache_hit_ratio": 0.0,
            }
        inp = int(d.get("input_tokens") or 0)
        cached = int(d.get("cached_tokens") or 0)
        return {
            "day": str(d.get("day") or fallback_day),
            "calls": int(d.get("calls") or 0),
            "settled_calls": int(d.get("settled_calls") or 0),
            "unknown_calls": int(d.get("unknown_calls") or 0),
            "cost_usd": _usd(int(d.get("amount_micro") or 0)),
            "estimated_usd": _usd(int(d.get("estimated_micro") or 0)),
            "mc_play_usd": _usd(int(d.get("mc_play_micro") or 0)),
            "mc_play_calls": int(d.get("mc_play_calls") or 0),
            "input_tokens": inp,
            "output_tokens": int(d.get("output_tokens") or 0),
            "cached_tokens": cached,
            "thought_tokens": int(d.get("thought_tokens") or 0),
            "cache_hit_ratio": _ratio(cached, inp),
        }

    today_summary = enrich_day(today_row, today)
    yesterday_summary = enrich_day(yesterday_row, yesterday)
    enriched_daily = [enrich_day(d) for d in daily_list]

    seven_day_total_micro = sum(int(d.get("amount_micro") or 0) for d in completed_7d)
    seven_day_calls = sum(int(d.get("calls") or 0) for d in completed_7d)
    seven_day_mc_micro = sum(int(d.get("mc_play_micro") or 0) for d in completed_7d)
    seven_day_input = sum(int(d.get("input_tokens") or 0) for d in completed_7d)
    seven_day_cached = sum(int(d.get("cached_tokens") or 0) for d in completed_7d)
    seven_day_unknown = sum(int(d.get("unknown_calls") or 0) for d in completed_7d)

    # 2. Cost & cache anomaly checks
    if yesterday_summary["cost_usd"] > daily_cost_threshold:
        add_anomaly(
            "warning",
            "daily_cost_high",
            f"Yesterday ({yesterday}) API cost ${yesterday_summary['cost_usd']:.2f} "
            f"exceeded ${daily_cost_threshold:.2f} threshold",
        )
    if today_summary["cost_usd"] > daily_cost_threshold:
        add_anomaly(
            "warning",
            "today_cost_high",
            f"Today ({today}) API cost so far ${today_summary['cost_usd']:.2f} "
            f"exceeded ${daily_cost_threshold:.2f} threshold",
        )
    if yesterday_summary["mc_play_usd"] > mc_cost_threshold:
        add_anomaly(
            "warning",
            "mc_play_cost_high",
            f"Yesterday ({yesterday}) mc.play cost ${yesterday_summary['mc_play_usd']:.2f} "
            f"exceeded ${mc_cost_threshold:.2f}/day threshold",
        )
    if today_summary["mc_play_usd"] > mc_cost_threshold:
        add_anomaly(
            "warning",
            "mc_play_today_cost_high",
            f"Today ({today}) mc.play cost so far ${today_summary['mc_play_usd']:.2f} "
            f"exceeded ${mc_cost_threshold:.2f}/day threshold",
        )

    active_prior = [d for d in prior_6d if int(d.get("input_tokens") or 0) > 0]
    if active_prior:
        prior_avg_cached = sum(int(d.get("cached_tokens") or 0) for d in active_prior) / len(
            active_prior
        )
        prior_avg_ratio = sum(
            _ratio(int(d.get("cached_tokens") or 0), int(d.get("input_tokens") or 0))
            for d in active_prior
        ) / len(active_prior)
        y_cached = yesterday_summary["cached_tokens"]
        y_input = yesterday_summary["input_tokens"]
        y_ratio = yesterday_summary["cache_hit_ratio"]
        if (prior_avg_cached >= 10_000 and y_cached < prior_avg_cached * 0.4) or (
            prior_avg_ratio >= 0.02 and y_input >= 100_000 and y_ratio < prior_avg_ratio * 0.4
        ):
            add_anomaly(
                "warning",
                "cache_tok_drop",
                f"Yesterday ({yesterday}) cached_tokens={y_cached:,} ({y_ratio * 100:.2f}%) "
                f"dropped sharply vs prior {len(active_prior)}d avg "
                f"{prior_avg_cached:,.0f} ({prior_avg_ratio * 100:.2f}%)",
            )

    active_7d = [d for d in completed_7d if int(d.get("input_tokens") or 0) > 0]
    if active_7d:
        avg_7d_cached = sum(int(d.get("cached_tokens") or 0) for d in active_7d) / len(active_7d)
        if (
            avg_7d_cached >= 10_000
            and today_summary["input_tokens"] >= 500_000
            and today_summary["cached_tokens"] == 0
        ):
            add_anomaly(
                "info",
                "today_cache_zero",
                f"Today ({today}) cached_tokens=0 across {today_summary['input_tokens']:,} "
                f"input tokens (7d avg cached={avg_7d_cached:,.0f})",
            )

    if yesterday_summary["calls"] > 0 and (
        yesterday_summary["unknown_calls"] >= 20
        or (yesterday_summary["unknown_calls"] / yesterday_summary["calls"]) >= 0.10
    ):
        add_anomaly(
            "warning",
            "ledger_unknown_spike",
            f"Yesterday ({yesterday}) had {yesterday_summary['unknown_calls']}/"
            f"{yesterday_summary['calls']} unknown-status ledger rows",
        )

    def enrich_breakdown(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out_rows = []
        for r in rows:
            inp = int(r.get("input_tokens") or 0)
            cached = int(r.get("cached_tokens") or 0)
            out_rows.append(
                {
                    "lane": r.get("lane", ""),
                    "root_kind": r.get("root_kind", ""),
                    "calls": int(r.get("calls") or 0),
                    "cost_usd": _usd(int(r.get("amount_micro") or 0)),
                    "input_tokens": inp,
                    "output_tokens": int(r.get("output_tokens") or 0),
                    "cached_tokens": cached,
                    "cache_hit_ratio": _ratio(cached, inp),
                }
            )
        return out_rows

    # 3. Decision audit & Bilibili patrol runs
    da = sqlite_data.get("decision_audit") or {}
    ae_24h = list(da.get("audit_events_24h") or [])
    block_24h_total = sum(
        int(row.get("count") or 0) for row in ae_24h if row.get("code") in _BLOCK_AUDIT_CODES
    )
    if block_24h_total >= 15:
        add_anomaly(
            "warning",
            "audit_block_spike",
            f"High 24h audit block/error event volume: {block_24h_total} events",
        )

    bp = sqlite_data.get("bili_patrol_runs") or {}
    bp_recent = list(bp.get("recent") or [])
    bp_7d_counts = dict(bp.get("status_counts_7d") or {})
    if int(bp_7d_counts.get("failed") or 0) > 0:
        add_anomaly(
            "warning",
            "bili_patrol_failed",
            f"bili_patrol_runs had {bp_7d_counts['failed']} failed run(s) in the last 7 days",
        )

    # 4. Event ledger counts
    el = sqlite_data.get("event_ledger") or {}
    el_highlights = el.get("highlights") or {}
    oc = el_highlights.get("owner_commitment") or {}
    mc_bp = el_highlights.get("mc_build_plan") or {}
    if int(oc.get("expiring_24h") or 0) > 0:
        add_anomaly(
            "info",
            "owner_commitment_expiring",
            f"{oc['expiring_24h']} pending owner_commitment item(s) expiring within 24h",
        )
    if int(mc_bp.get("expiring_24h") or 0) > 0:
        add_anomaly(
            "info",
            "mc_build_plan_expiring",
            f"{mc_bp['expiring_24h']} pending mc_build_plan item(s) expiring within 24h",
        )

    # 5. Automation bridge, roaming summaries & bili drafts
    ab = sqlite_data.get("automation_bridge") or {}
    rs_last_5 = list(ab.get("roaming_summaries_last_5") or [])
    rs_by_day = {str(r.get("day") or ""): str(r.get("status") or "") for r in rs_last_5}
    if yesterday and rs_by_day.get(yesterday) != "done":
        y_status = rs_by_day.get(yesterday, "missing")
        add_anomaly(
            "warning",
            "roaming_summary_incomplete",
            f"Yesterday ({yesterday}) roaming_summaries status is {y_status!r}",
        )

    rec_24h = dict(ab.get("receipts_24h_by_status") or {})
    bad_receipts = int(rec_24h.get("failed") or 0) + int(rec_24h.get("rejected") or 0)
    if ab.get("receipts_table_exists") and bad_receipts > 0:
        add_anomaly(
            "warning",
            "automation_receipts_issues",
            f"automation_inbox_receipts recorded {bad_receipts} failed/rejected item(s) in 24h",
        )

    bili_drafts = ab.get("bili_dynamic_drafts") or {}
    pending_drafts = int(bili_drafts.get("pending_approval") or 0)
    if pending_drafts > 0:
        add_anomaly(
            "info",
            "bili_drafts_pending",
            f"{pending_drafts} Bilibili dynamic draft(s) awaiting manual approval",
        )

    severities = {a["severity"] for a in anomalies}
    if "critical" in severities:
        overall_status = "critical"
    elif "warning" in severities:
        overall_status = "warning"
    elif "info" in severities:
        overall_status = "ok_with_notes"
    else:
        overall_status = "ok"

    return {
        "meta": {
            "ssh_host": ssh_host,
            "remote_hostname": raw.get("hostname", "unknown"),
            "bot_container": raw.get("bot_container", ""),
            "fallback_attempts": attempts,
            "collected_at": sqlite_data.get("collected_at"),
            "today": today,
            "yesterday": yesterday,
            "thresholds": {
                "daily_cost_usd": daily_cost_threshold,
                "mc_play_cost_usd": mc_cost_threshold,
            },
        },
        "status": overall_status,
        "anomalies": anomalies,
        "containers": {
            "total": len(containers),
            "running": running_count,
            "unhealthy": unhealthy,
            "missing_core": missing_core,
            "items": containers,
        },
        "costs": {
            "today": today_summary,
            "yesterday": yesterday_summary,
            "seven_day_completed": {
                "days_present": len(completed_7d),
                "calls": seven_day_calls,
                "cost_usd": _usd(seven_day_total_micro),
                "avg_daily_usd": round(_usd(seven_day_total_micro) / max(len(completed_7d), 1), 4),
                "mc_play_usd": _usd(seven_day_mc_micro),
                "input_tokens": seven_day_input,
                "cached_tokens": seven_day_cached,
                "cache_hit_ratio": _ratio(seven_day_cached, seven_day_input),
                "unknown_calls": seven_day_unknown,
            },
            "daily": enriched_daily,
            "yesterday_breakdown": enrich_breakdown(
                list(costs_raw.get("yesterday_breakdown") or [])
            ),
            "seven_day_breakdown": enrich_breakdown(
                list(costs_raw.get("seven_day_breakdown") or [])
            ),
        },
        "decision_audit": {
            "count_24h": int(da.get("count_24h") or 0),
            "count_7d": int(da.get("count_7d") or 0),
            "total_retained": int(da.get("total_retained") or 0),
            "latest_at": da.get("latest_at"),
            "block_events_24h_total": block_24h_total,
            "audit_events_24h": ae_24h,
            "audit_events_7d": list(da.get("audit_events_7d") or []),
            "daily_metrics_yesterday": list(da.get("daily_metrics_yesterday") or []),
        },
        "bili_patrol_runs": {
            "recent": bp_recent,
            "status_counts_7d": bp_7d_counts,
            "plugin_bili_7d_calls": int(bp.get("plugin_bili_7d_calls") or 0),
            "plugin_bili_7d_usd": _usd(int(bp.get("plugin_bili_7d_amount_micro") or 0)),
            "plugin_bili_last_day": bp.get("plugin_bili_last_day"),
        },
        "event_ledger": {
            "highlights": {
                "owner_commitment": {
                    "pending": int(oc.get("pending") or 0),
                    "expiring_24h": int(oc.get("expiring_24h") or 0),
                    "expired_7d": int(oc.get("expired_7d") or 0),
                },
                "mc_build_plan": {
                    "pending": int(mc_bp.get("pending") or 0),
                    "expiring_24h": int(mc_bp.get("expiring_24h") or 0),
                    "expired_7d": int(mc_bp.get("expired_7d") or 0),
                },
            },
            "pending_by_type": list(el.get("pending_by_type") or []),
            "expired_7d_by_type": list(el.get("expired_7d_by_type") or []),
        },
        "automation_bridge": {
            "receipts_table_exists": bool(ab.get("receipts_table_exists")),
            "receipts_by_kind_status": list(ab.get("receipts_by_kind_status") or []),
            "receipts_24h_by_status": rec_24h,
            "recent_receipts": list(ab.get("recent_receipts") or []),
            "roaming_summaries_last_5": rs_last_5,
            "bili_dynamic_drafts": {
                "pending_approval": pending_drafts,
                "created_7d": int(bili_drafts.get("created_7d") or 0),
                "by_status_source": list(bili_drafts.get("by_status_source") or []),
            },
        },
    }


def _status_badge(status: str) -> str:
    return {
        "ok": "OK",
        "ok_with_notes": "OK (with notes)",
        "warning": "WARNING",
        "critical": "CRITICAL",
    }.get(status, status.upper())


def render_markdown(report: dict[str, Any]) -> str:
    """Format the analyzed ops snapshot as concise, scannable Markdown."""
    meta = report.get("meta") or {}
    status = str(report.get("status") or "unknown")
    anomalies = list(report.get("anomalies") or [])
    containers = report.get("containers") or {}

    lines: list[str] = [
        f"# Hakimi-Surf Daily Ops Report ({meta.get('today') or 'N/A'})",
        "",
        f"- **Status**: `{_status_badge(status)}`",
        f"- **SSH Host**: `{meta.get('ssh_host')}` (remote: `{meta.get('remote_hostname')}`, "
        f"bot: `{meta.get('bot_container') or 'N/A'}`)",
        f"- **Collected At**: `{meta.get('collected_at') or meta.get('generated_at')}`",
    ]
    if meta.get("fallback_attempts"):
        fb = ", ".join(f"{a['host']}({a['error']})" for a in meta["fallback_attempts"])
        lines.append(f"- **SSH Fallback**: `{fb}`")

    lines.extend(["", "## Anomalies & Flags"])
    if not anomalies:
        lines.append("- None. All monitored checks within normal thresholds.")
    else:
        for item in anomalies:
            sev = str(item.get("severity") or "info").upper()
            lines.append(f"- **[{sev}]** `{item.get('code')}`: {item.get('message')}")

    # Section a: Container health
    lines.extend(
        [
            "",
            "## 1. Container Health (`hakimi-*` & `hermes-agent`)",
            f"- Running: **{containers.get('running', 0)} / {containers.get('total', 0)}**",
            f"- Unhealthy / Non-running: **{len(containers.get('unhealthy') or [])}**",
            f"- Missing Core Services: **{len(containers.get('missing_core') or [])}**"
            + (
                f" (`{', '.join(containers['missing_core'])}`)"
                if containers.get("missing_core")
                else ""
            ),
        ]
    )
    if containers.get("unhealthy"):
        lines.append("")
        lines.append("| Container | State | Status | Image |")
        lines.append("| :--- | :--- | :--- | :--- |")
        for c in containers["unhealthy"]:
            lines.append(
                f"| `{c['name']}` | `{c.get('state')}` | {c.get('status')} | `{c.get('image')}` |"
            )

    if report.get("sqlite_error"):
        lines.extend(
            [
                "",
                "## 2-5. SQLite Telemetry",
                f"- Unavailable: `{report['sqlite_error']}`",
            ]
        )
        return "\n".join(lines) + "\n"

    # Section b: Cost breakdown
    costs = report["costs"]
    y = costs["yesterday"]
    t = costs["today"]
    w7 = costs["seven_day_completed"]
    lines.extend(
        [
            "",
            "## 2. API Cost & Cache Breakdown",
            f"- **Yesterday (`{y['day']}`)**: **${y['cost_usd']:.4f}** "
            f"({y['calls']} calls; `mc.play` ${y['mc_play_usd']:.4f} / {y['mc_play_calls']} calls; "
            f"in={y['input_tokens']:,}, out={y['output_tokens']:,}, "
            f"cached={y['cached_tokens']:,} [{y['cache_hit_ratio'] * 100:.2f}%])",
            f"- **Today so far (`{t['day']}`)**: **${t['cost_usd']:.4f}** "
            f"({t['calls']} calls; `mc.play` ${t['mc_play_usd']:.4f}; "
            f"cached={t['cached_tokens']:,} [{t['cache_hit_ratio'] * 100:.2f}%])",
            f"- **7-Day Completed ({w7['days_present']}d)**: **${w7['cost_usd']:.4f}** "
            f"(avg **${w7['avg_daily_usd']:.4f}/d**, {w7['calls']} calls, "
            f"`mc.play` ${w7['mc_play_usd']:.4f}, "
            f"cache hit {w7['cache_hit_ratio'] * 100:.2f}%, unknown rows={w7['unknown_calls']})",
            "",
            "### Daily Trend",
            "| Day | Calls | Cost (USD) | `mc.play` (USD) | Input Tok | Cached Tok | Cache % | "
            "Unknown |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for d in costs["daily"][:8]:
        lines.append(
            f"| `{d['day']}` | {d['calls']} | ${d['cost_usd']:.4f} | ${d['mc_play_usd']:.4f} | "
            f"{d['input_tokens']:,} | {d['cached_tokens']:,} | "
            f"{d['cache_hit_ratio'] * 100:.2f}% | {d['unknown_calls']} |"
        )

    if costs["yesterday_breakdown"]:
        lines.extend(
            [
                "",
                f"### Yesterday Breakdown (`{y['day']}`)",
                "| Lane | Root Kind | Calls | Cost (USD) | Input Tok | Cached Tok |",
                "| :--- | :--- | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in costs["yesterday_breakdown"][:12]:
            lines.append(
                f"| `{row['lane']}` | `{row['root_kind']}` | {row['calls']} | "
                f"${row['cost_usd']:.4f} | {row['input_tokens']:,} | {row['cached_tokens']:,} |"
            )

    if costs["seven_day_breakdown"]:
        lines.extend(
            [
                "",
                "### 7-Day Completed Top Breakdown",
                "| Lane | Root Kind | Calls | Cost (USD) | Cached Tok |",
                "| :--- | :--- | ---: | ---: | ---: |",
            ]
        )
        for row in costs["seven_day_breakdown"][:10]:
            lines.append(
                f"| `{row['lane']}` | `{row['root_kind']}` | {row['calls']} | "
                f"${row['cost_usd']:.4f} | {row['cached_tokens']:,} |"
            )

    # Section c: Decision audit & Bilibili patrol runs
    da = report["decision_audit"]
    bp = report["bili_patrol_runs"]
    lines.extend(
        [
            "",
            "## 3. Decision Audit & Bilibili Patrol Runs",
            f"- **`decision_audit` (metadata only)**: 24h=`{da['count_24h']}`, "
            f"7d=`{da['count_7d']}`, retained=`{da['total_retained']}`, "
            f"latest=`{da['latest_at'] or 'N/A'}`",
            f"- **`audit_events` (24h block/error codes)**: total=`{da['block_events_24h_total']}`",
        ]
    )
    if da["audit_events_24h"]:
        summary_24h = ", ".join(
            f"`{r['code']}@{r['source']}`={r['count']}" for r in da["audit_events_24h"][:8]
        )
        lines.append(f"  - 24h breakdown: {summary_24h}")
    elif da["audit_events_7d"]:
        summary_7d = ", ".join(
            f"`{r['code']}@{r['source']}`={r['count']}" for r in da["audit_events_7d"][:8]
        )
        lines.append(f"  - 7d breakdown: {summary_7d}")

    bp_counts_str = (
        ", ".join(f"`{k}`={v}" for k, v in sorted(bp["status_counts_7d"].items()))
        if bp["status_counts_7d"]
        else "none"
    )
    lines.append(
        f"- **`bili_patrol_runs`**: 7d statuses={bp_counts_str}; "
        f"plugin `bilibili_surf` 7d ledger calls=`{bp['plugin_bili_7d_calls']}` "
        f"(${bp['plugin_bili_7d_usd']:.4f}, last=`{bp['plugin_bili_last_day'] or 'N/A'}`)"
    )
    if bp["recent"]:
        lines.extend(
            [
                "",
                "| Day | Slot | Status | Reason |",
                "| :--- | :--- | :--- | :--- |",
            ]
        )
        for row in bp["recent"][:6]:
            lines.append(
                f"| `{row['day']}` | `{row['slot']}` | `{row['status']}` | "
                f"`{row['reason'] or '-'}` |"
            )

    # Section d: Event ledger
    el = report["event_ledger"]
    oc = el["highlights"]["owner_commitment"]
    mc_bp = el["highlights"]["mc_build_plan"]
    lines.extend(
        [
            "",
            "## 4. Event Ledger Counts (Zero Private Bodies)",
            f"- **`owner_commitment`**: pending=`{oc['pending']}`, "
            f"expiring<24h=`{oc['expiring_24h']}`, expired(7d)=`{oc['expired_7d']}`",
            f"- **`mc_build_plan`**: pending=`{mc_bp['pending']}`, "
            f"expiring<24h=`{mc_bp['expiring_24h']}`, expired(7d)=`{mc_bp['expired_7d']}`",
        ]
    )
    if el["pending_by_type"] or el["expired_7d_by_type"]:
        lines.extend(
            [
                "",
                "| Bucket | Source Module | Event Type | Visibility | Count | Expiring <24h |",
                "| :--- | :--- | :--- | :--- | ---: | ---: |",
            ]
        )
        for row in el["pending_by_type"]:
            lines.append(
                f"| `pending` | `{row['source_module']}` | `{row['event_type']}` | "
                f"`{row['visibility']}` | {row['count']} | {row['expiring_24h']} |"
            )
        for row in el["expired_7d_by_type"]:
            lines.append(
                f"| `expired_7d` | `{row['source_module']}` | `{row['event_type']}` | "
                f"`{row['visibility']}` | {row['count']} | - |"
            )

    # Section e: Automation bridge
    ab = report["automation_bridge"]
    bd = ab["bili_dynamic_drafts"]
    lines.extend(["", "## 5. Automation Bridge, Patrol Diary & Bilibili Drafts"])
    if not ab["receipts_table_exists"]:
        lines.append(
            "- **`automation_inbox_receipts`**: table not present yet (bridge not migrated)"
        )
    else:
        rec_summary = (
            ", ".join(
                f"`{r['kind']}:{r['status']}`={r['count']}" for r in ab["receipts_by_kind_status"]
            )
            if ab["receipts_by_kind_status"]
            else "0 receipts"
        )
        lines.append(f"- **`automation_inbox_receipts`**: {rec_summary}")
        if ab["recent_receipts"]:
            latest_rec = ab["recent_receipts"][0]
            lines.append(
                f"  - Latest receipt: `{latest_rec['kind']}` -> `{latest_rec['status']}` "
                f"at `{latest_rec['processed_at']}`"
            )

    rs_str = (
        ", ".join(f"`{r['day']}`={r['status']}" for r in ab["roaming_summaries_last_5"])
        if ab["roaming_summaries_last_5"]
        else "none"
    )
    lines.append(f"- **`roaming_summaries` (last 5d)**: {rs_str}")
    lines.append(
        f"- **`bili_dynamic_drafts`**: `pending_approval`=`{bd['pending_approval']}`, "
        f"created(7d)=`{bd['created_7d']}`"
    )

    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only daily ops health check for hakimi-surf on DX4600.",
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument(
        "--markdown",
        action="store_true",
        help="Render structured Markdown report (default).",
    )
    fmt.add_argument(
        "--json",
        action="store_true",
        help="Render structured JSON report.",
    )
    parser.add_argument(
        "--host",
        default="",
        help="Override SSH host (default: try DX4600, then dx4600-tailscale, then DX4600-remote).",
    )
    parser.add_argument(
        "--connect-timeout",
        type=int,
        default=DEFAULT_CONNECT_TIMEOUT,
        help="SSH ConnectTimeout seconds per host attempt (default: 3).",
    )
    parser.add_argument(
        "--command-timeout",
        type=int,
        default=DEFAULT_COMMAND_TIMEOUT,
        help="Overall SSH command timeout in seconds (default: 25).",
    )
    parser.add_argument(
        "--daily-cost-threshold",
        type=float,
        default=DEFAULT_DAILY_COST_THRESHOLD,
        help="Daily total USD anomaly threshold (default: 3.50).",
    )
    parser.add_argument(
        "--mc-cost-threshold",
        type=float,
        default=DEFAULT_MC_COST_THRESHOLD,
        help="Daily mc.play USD anomaly threshold (default: 1.50).",
    )
    parser.add_argument(
        "--fail-on-anomaly",
        action="store_true",
        help="Exit with code 2 if warning/critical anomalies are detected.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    hosts: tuple[str, ...] = (args.host,) if args.host else DEFAULT_HOSTS

    try:
        ssh_host, raw, attempts = collect_remote_snapshot(
            hosts=hosts,
            connect_timeout=args.connect_timeout,
            command_timeout=args.command_timeout,
        )
    except Exception as exc:
        err_payload = {
            "status": "error",
            "error": str(exc),
            "generated_at": datetime.now(tz=SHANGHAI_TZ).isoformat(timespec="seconds"),
        }
        if args.json:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print(f"# Hakimi-Surf Daily Ops Report\n\n- **Status**: `ERROR`\n- **Error**: {exc}\n")
        return 1

    report = analyze_snapshot(
        ssh_host,
        raw,
        attempts,
        daily_cost_threshold=args.daily_cost_threshold,
        mc_cost_threshold=args.mc_cost_threshold,
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report), end="")

    if args.fail_on_anomaly and report.get("status") in ("warning", "critical"):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
