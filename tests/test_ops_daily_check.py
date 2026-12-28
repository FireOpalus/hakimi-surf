"""Unit tests for scripts/ops_daily_check.py (mocked SSH, anomaly flags & formatting)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "ops_daily_check.py"
_SPEC = importlib.util.spec_from_file_location("ops_daily_check", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
ops = importlib.util.module_from_spec(_SPEC)
sys.modules["ops_daily_check"] = ops
_SPEC.loader.exec_module(ops)


def _all_core_docker_lines(overrides: dict[str, tuple[str, str]] | None = None) -> list[str]:
    """Generate healthy docker ps lines for all CORE_CONTAINERS plus optional overrides."""
    overrides = overrides or {}
    names = [
        "hakimi-surf-hakimi-bot-1",
        "hakimi-surf-hakimi-admin-1",
        "hakimi-surf-hakimi-voice-gateway-1",
        "hakimi-surf-hakimi-plugin-minecraft-1",
        "hakimi-surf-hakimi-plugin-bilibili-1",
        "hakimi-surf-hakimi-plugin-telegram-1",
        "hakimi-surf-hakimi-plugin-hands-1",
        "hakimi-surf-hakimi-plugin-web-tools-1",
        "hakimi-surf-hakimi-plugin-doc-render-1",
        "hakimi-surf-hakimi-plugin-weather-1",
        "hakimi-song-finder-hakimi-plugin-song-finder-1",
        "hermes-agent",
        "hakimi-surf-hakimi-netgw-1",
        "hakimi-surf-hakimi-kr-bridge-1",
        "hakimi-surf-hakimi-egress-1",
        "hakimi-node-agent-hakimi-node-agent-1",
        "hakimi-node-agent-hakimi-mc-agent-1",
        "hakimi-napcat-shanghai-napcat-1",
        "unrelated-nginx",
    ]
    lines: list[str] = []
    for name in names:
        state, status = overrides.get(name, ("running", "Up 2 days (healthy)"))
        lines.append(f"{name}\t{state}\t{status}\t{name}:latest")
    return lines


def _sample_sqlite_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "collected_at": "2026-12-22T11:00:00+08:00",
        "today": "2026-12-22",
        "yesterday": "2026-12-21",
        "seven_days_start": "2026-12-15",
        "costs": {
            "daily": [
                {
                    "day": "2026-12-22",
                    "calls": 120,
                    "settled_calls": 119,
                    "unknown_calls": 1,
                    "amount_micro": 650_000,
                    "estimated_micro": 640_000,
                    "input_tokens": 300_000,
                    "output_tokens": 12_000,
                    "cached_tokens": 25_000,
                    "thought_tokens": 10_000,
                    "mc_play_micro": 250_000,
                    "mc_play_calls": 40,
                },
                {
                    "day": "2026-12-21",
                    "calls": 500,
                    "settled_calls": 498,
                    "unknown_calls": 2,
                    "amount_micro": 2_100_000,
                    "estimated_micro": 2_050_000,
                    "input_tokens": 1_500_000,
                    "output_tokens": 30_000,
                    "cached_tokens": 60_000,
                    "thought_tokens": 50_000,
                    "mc_play_micro": 900_000,
                    "mc_play_calls": 160,
                },
                {
                    "day": "2026-12-20",
                    "calls": 480,
                    "settled_calls": 480,
                    "unknown_calls": 0,
                    "amount_micro": 1_900_000,
                    "estimated_micro": 1_900_000,
                    "input_tokens": 1_400_000,
                    "output_tokens": 25_000,
                    "cached_tokens": 70_000,
                    "thought_tokens": 45_000,
                    "mc_play_micro": 800_000,
                    "mc_play_calls": 150,
                },
                {
                    "day": "2026-12-19",
                    "calls": 510,
                    "settled_calls": 509,
                    "unknown_calls": 1,
                    "amount_micro": 2_050_000,
                    "estimated_micro": 2_000_000,
                    "input_tokens": 1_550_000,
                    "output_tokens": 28_000,
                    "cached_tokens": 65_000,
                    "thought_tokens": 48_000,
                    "mc_play_micro": 850_000,
                    "mc_play_calls": 155,
                },
            ],
            "yesterday_breakdown": [
                {
                    "lane": "proactive",
                    "root_kind": "mc.play",
                    "calls": 160,
                    "amount_micro": 900_000,
                    "input_tokens": 420_000,
                    "output_tokens": 10_000,
                    "cached_tokens": 5_000,
                    "thought_tokens": 20_000,
                },
                {
                    "lane": "chat",
                    "root_kind": "qq.reply",
                    "calls": 100,
                    "amount_micro": 700_000,
                    "input_tokens": 500_000,
                    "output_tokens": 12_000,
                    "cached_tokens": 55_000,
                    "thought_tokens": 15_000,
                },
            ],
            "seven_day_breakdown": [
                {
                    "lane": "proactive",
                    "root_kind": "mc.play",
                    "calls": 465,
                    "amount_micro": 2_550_000,
                    "input_tokens": 1_250_000,
                    "output_tokens": 30_000,
                    "cached_tokens": 15_000,
                },
            ],
        },
        "decision_audit": {
            "count_24h": 3,
            "count_7d": 18,
            "total_retained": 30,
            "latest_at": "2026-12-22T10:30:00+08:00",
            "audit_events_24h": [{"code": "content_blocked", "source": "qq", "count": 2}],
            "audit_events_7d": [{"code": "content_blocked", "source": "qq", "count": 9}],
            "daily_metrics_yesterday": [],
        },
        "bili_patrol_runs": {
            "recent": [
                {
                    "day": "2026-12-21",
                    "slot": "20:30",
                    "status": "done",
                    "reason": "",
                    "created_at": "2026-12-21T20:31:00+08:00",
                }
            ],
            "status_counts_7d": {"done": 14},
            "plugin_bili_7d_calls": 92,
            "plugin_bili_7d_amount_micro": 850_000,
            "plugin_bili_last_day": "2026-12-22",
        },
        "event_ledger": {
            "pending_by_type": [
                {
                    "source_module": "owner_chat",
                    "event_type": "owner_commitment",
                    "visibility": "owner_private",
                    "count": 2,
                    "expiring_24h": 0,
                },
                {
                    "source_module": "minecraft",
                    "event_type": "mc_build_plan",
                    "visibility": "public",
                    "count": 1,
                    "expiring_24h": 0,
                },
            ],
            "expired_7d_by_type": [
                {
                    "source_module": "minecraft",
                    "event_type": "mc_session_recap",
                    "visibility": "public",
                    "count": 5,
                }
            ],
            "highlights": {
                "owner_commitment": {"pending": 2, "expiring_24h": 0, "expired_7d": 0},
                "mc_build_plan": {"pending": 1, "expiring_24h": 0, "expired_7d": 0},
            },
        },
        "automation_bridge": {
            "receipts_table_exists": True,
            "receipts_by_kind_status": [
                {"kind": "diary_summary", "status": "applied", "count": 4},
                {"kind": "mc_strategy", "status": "applied", "count": 3},
            ],
            "receipts_24h_by_status": {"applied": 2},
            "recent_receipts": [
                {
                    "kind": "diary_summary",
                    "status": "applied",
                    "processed_at": "2026-12-21T23:58:00+08:00",
                }
            ],
            "roaming_summaries_last_5": [
                {
                    "day": "2026-12-21",
                    "status": "done",
                    "created_at": "2026-12-21T23:58:00+08:00",
                },
                {
                    "day": "2026-12-20",
                    "status": "done",
                    "created_at": "2026-12-20T23:58:00+08:00",
                },
            ],
            "bili_dynamic_drafts": {
                "by_status_source": [],
                "pending_approval": 0,
                "created_7d": 0,
            },
        },
    }
    base.update(overrides)
    return base


def _build_ssh_stdout(
    docker_lines: list[str],
    sqlite_payload: dict[str, Any] | None,
    *,
    bot_container: str = "hakimi-surf-hakimi-bot-1",
    docker_rc: int = 0,
    sqlite_rc: int = 0,
) -> str:
    sqlite_json = json.dumps(sqlite_payload, ensure_ascii=False) if sqlite_payload else ""
    return "\n".join(
        [
            "___OPS_HOST___",
            "DX4600-7C57",
            "___OPS_DOCKER_RC___",
            str(docker_rc),
            "___OPS_DOCKER_PS___",
            *docker_lines,
            "___OPS_BOT_CONTAINER___",
            bot_container,
            "___OPS_SQLITE_JSON___",
            sqlite_json,
            "___OPS_SQLITE_RC___",
            str(sqlite_rc),
        ]
    )


def test_healthy_report_markdown_and_json(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    stdout = _build_ssh_stdout(_all_core_docker_lines(), _sample_sqlite_payload())
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(ops.subprocess, "run", fake_run)

    rc = ops.main(["--markdown"])
    assert rc == 0
    assert len(calls) == 1
    assert calls[0][-2] == "DX4600"

    md = capsys.readouterr().out
    assert "# Hakimi-Surf Daily Ops Report (2026-12-22)" in md
    assert "`OK`" in md
    assert "Running: **18 / 18**" in md
    assert "unrelated-nginx" not in md
    assert "**Yesterday (`2026-12-21`)**: **$2.1000**" in md
    assert "**`owner_commitment`**: pending=`2`" in md
    assert "**`mc_build_plan`**: pending=`1`" in md
    assert "`diary_summary:applied`=4" in md

    rc_json = ops.main(["--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["anomalies"] == []
    assert payload["containers"]["missing_core"] == []
    assert payload["costs"]["yesterday"]["cost_usd"] == 2.1


def test_ssh_fast_fallback_from_lan_to_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = _build_ssh_stdout(_all_core_docker_lines(), _sample_sqlite_payload())
    seen_hosts: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        host = cmd[-2]
        seen_hosts.append(host)
        if host in {"DX4600", "dx4600-tailscale"}:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=3)
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(ops.subprocess, "run", fake_run)

    ssh_host, raw, attempts = ops.collect_remote_snapshot()
    assert seen_hosts == ["DX4600", "dx4600-tailscale", "DX4600-remote"]
    assert ssh_host == "DX4600-remote"
    assert attempts == [
        {"host": "DX4600", "error": "timeout"},
        {"host": "dx4600-tailscale", "error": "timeout"},
    ]
    assert raw["hostname"] == "DX4600-7C57"


def test_host_override_does_not_fallback(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    seen_hosts: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_hosts.append(cmd[-2])
        return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="Connection refused")

    monkeypatch.setattr(ops.subprocess, "run", fake_run)

    rc = ops.main(["--host", "custom-nas", "--json"])
    assert rc == 1
    assert seen_hosts == ["custom-nas"]
    err = json.loads(capsys.readouterr().out)
    assert err["status"] == "error"
    assert "custom-nas" in err["error"]


def test_rejects_invalid_host_flag_injection() -> None:
    with pytest.raises(ValueError, match="Invalid SSH host"):
        ops._validate_host("-oProxyCommand=evil")


def test_cost_cache_container_and_bridge_anomalies() -> None:
    docker_lines = _all_core_docker_lines(
        {
            "hakimi-surf-hakimi-plugin-minecraft-1": (
                "restarting",
                "Restarting (1) 5 seconds ago",
            ),
            "hermes-agent": ("running", "Up 2 hours (unhealthy)"),
        }
    )
    # Remove one core container (hakimi-admin) to test missing_core detection.
    docker_lines = [line for line in docker_lines if "hakimi-admin" not in line]

    sqlite_data = _sample_sqlite_payload()
    # Yesterday cost $4.20 (> $3.50), mc.play $1.95 (> $1.50), cached_tokens collapsed 67.5k -> 1k
    sqlite_data["costs"]["daily"][1]["amount_micro"] = 4_200_000
    sqlite_data["costs"]["daily"][1]["mc_play_micro"] = 1_950_000
    sqlite_data["costs"]["daily"][1]["cached_tokens"] = 1_000
    sqlite_data["bili_patrol_runs"]["status_counts_7d"] = {"done": 10, "failed": 2}
    sqlite_data["event_ledger"]["highlights"]["owner_commitment"]["expiring_24h"] = 3
    sqlite_data["event_ledger"]["highlights"]["mc_build_plan"]["expiring_24h"] = 1
    sqlite_data["automation_bridge"]["roaming_summaries_last_5"] = [
        {"day": "2026-12-21", "status": "failed", "created_at": "2026-12-21T23:55:00+08:00"}
    ]
    sqlite_data["automation_bridge"]["receipts_24h_by_status"] = {"applied": 1, "rejected": 2}
    sqlite_data["automation_bridge"]["bili_dynamic_drafts"]["pending_approval"] = 2

    raw = ops.parse_remote_output(_build_ssh_stdout(docker_lines, sqlite_data))
    report = ops.analyze_snapshot("DX4600-remote", raw, [])

    assert report["status"] == "critical"
    codes = {a["code"] for a in report["anomalies"]}
    assert {
        "container_unhealthy",
        "core_container_missing",
        "daily_cost_high",
        "mc_play_cost_high",
        "cache_tok_drop",
        "bili_patrol_failed",
        "owner_commitment_expiring",
        "mc_build_plan_expiring",
        "roaming_summary_incomplete",
        "automation_receipts_issues",
        "bili_drafts_pending",
    }.issubset(codes)
    assert "hakimi-admin" in report["containers"]["missing_core"]

    md = ops.render_markdown(report)
    assert "`CRITICAL`" in md
    assert "`daily_cost_high`" in md
    assert "`mc_play_cost_high`" in md
    assert "`cache_tok_drop`" in md
    assert "hakimi-surf-hakimi-plugin-minecraft-1" in md
    assert "hermes-agent" in md


def test_missing_receipts_table_handled_gracefully() -> None:
    sqlite_data = _sample_sqlite_payload()
    sqlite_data["automation_bridge"]["receipts_table_exists"] = False
    sqlite_data["automation_bridge"]["receipts_by_kind_status"] = []
    sqlite_data["automation_bridge"]["receipts_24h_by_status"] = {}
    sqlite_data["automation_bridge"]["recent_receipts"] = []

    raw = ops.parse_remote_output(_build_ssh_stdout(_all_core_docker_lines(), sqlite_data))
    report = ops.analyze_snapshot("DX4600", raw, [])
    assert report["status"] == "ok"
    md = ops.render_markdown(report)
    assert "table not present yet" in md


def test_bot_down_still_reports_container_health() -> None:
    docker_lines = _all_core_docker_lines(
        {"hakimi-surf-hakimi-bot-1": ("exited", "Exited (137) 1 minute ago")}
    )
    raw = ops.parse_remote_output(
        _build_ssh_stdout(docker_lines, None, bot_container="", sqlite_rc=2)
    )
    report = ops.analyze_snapshot("DX4600-remote", raw, [])
    assert report["status"] == "critical"
    codes = {a["code"] for a in report["anomalies"]}
    assert "container_unhealthy" in codes
    assert "sqlite_unavailable" in codes
    md = ops.render_markdown(report)
    assert "hakimi-bot container not running" in md


def test_remote_collector_uses_readonly_sqlite_and_never_touches_blobs() -> None:
    src = ops._REMOTE_SQLITE_COLLECTOR
    assert "file:/app/data/hakimi.sqlite3?mode=ro" in src
    assert "PRAGMA query_only = ON" in src
    assert "body_blob" not in src
    assert "SELECT payload" not in src
    assert "plugin_credentials" not in src
    assert "owner_memory_entries" not in src
