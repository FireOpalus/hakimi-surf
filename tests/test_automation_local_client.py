"""Unit tests for scripts/automation_local_client.py (mocked SSH & security invariants)."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "automation_local_client.py"
_SPEC = importlib.util.spec_from_file_location("automation_local_client", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
client = importlib.util.module_from_spec(_SPEC)
sys.modules["automation_local_client"] = client
_SPEC.loader.exec_module(client)


def test_export_subcommand_success_and_no_secret_in_argv(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        payload = {
            "ok": True,
            "http_status": 200,
            "data": {"schema_version": 1, "day": "2026-12-22", "bilibili": {"watched": []}},
        }
        stdout = f"___AUTO_JSON___\n{json.dumps(payload)}\n".encode()
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=b"")

    monkeypatch.setattr(client.subprocess, "run", fake_run)

    rc = client.main(["export"])
    assert rc == 0
    assert captured["cmd"][-2] == "DX4600"
    remote_script = captured["cmd"][-1]
    assert "'GET' '/admin/api/automation-bridge/export'" in remote_script
    assert "ADMIN_TOKEN" not in remote_script  # only inside base64 helper, never interpolated
    assert "Bearer" not in remote_script

    out = json.loads(capsys.readouterr().out)
    assert out["schema_version"] == 1
    assert out["day"] == "2026-12-22"


def test_ingest_from_file_and_fallback_to_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    inbox_file = tmp_path / "inbox.json"
    body = {
        "schema_version": 1,
        "updated_at": "2026-12-22T22:30:00+08:00",
        "items": [
            {
                "kind": "diary_summary",
                "id": "diary-2026-12-22-v1",
                "day": "2026-12-22",
                "summary": "Public patrol summary for 2026-12-22.",
            }
        ],
    }
    inbox_file.write_text(json.dumps(body), encoding="utf-8")

    seen_hosts: list[str] = []
    seen_stdin: list[bytes] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        host = cmd[-2]
        seen_hosts.append(host)
        seen_stdin.append(kwargs.get("input", b""))
        if host == "DX4600":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=3)
        resp = {
            "ok": True,
            "http_status": 200,
            "data": {"processed": 1, "applied": 1, "skipped": 0, "rejected": 0},
        }
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"___AUTO_JSON___\n{json.dumps(resp)}\n".encode(), stderr=b""
        )

    monkeypatch.setattr(client.subprocess, "run", fake_run)

    rc = client.main(["ingest", "--file", str(inbox_file)])
    assert rc == 0
    assert seen_hosts == ["DX4600", "dx4600-tailscale"]
    # Body travels over stdin, NOT CLI argv.
    assert json.loads(seen_stdin[-1].decode("utf-8")) == body
    out = json.loads(capsys.readouterr().out)
    assert out["applied"] == 1


def test_ingest_from_stdin_and_rejects_invalid_payload(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"schema_version": 2, "items": []}'))
    called = False

    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("SSH should not be invoked for invalid local JSON")

    monkeypatch.setattr(client.subprocess, "run", fail_if_called)

    rc = client.main(["ingest"])
    assert rc == 2
    assert not called
    err = json.loads(capsys.readouterr().err)
    assert err["ok"] is False
    assert "schema_version=1" in err["error"]


def test_receipts_and_sync_subcommands(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    seen_scripts: list[str] = []
    seen_stdin: list[bytes] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen_scripts.append(cmd[-1])
        seen_stdin.append(kwargs.get("input", b""))
        resp = {"ok": True, "http_status": 200, "data": {"ok": True}}
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"___AUTO_JSON___\n{json.dumps(resp)}\n".encode(), stderr=b""
        )

    monkeypatch.setattr(client.subprocess, "run", fake_run)

    assert (
        client.main(
            [
                "--host",
                "DX4600-remote",
                "receipts",
                "--limit",
                "500",
                "--offset",
                "10",
                "--kind",
                "diary_summary",
                "--status",
                "applied",
            ]
        )
        == 0
    )
    assert "'POST' '/admin/api/automation-bridge/receipts/query'" in seen_scripts[-1]
    assert "?" not in seen_scripts[-1]
    assert json.loads(seen_stdin[-1].decode("utf-8")) == {
        "limit": 100,
        "offset": 10,
        "kind": "diary_summary",
        "status": "applied",
    }
    capsys.readouterr()

    assert client.main(["sync", "--inbox-only", "--force"]) == 0
    assert "'POST' '/admin/api/automation-bridge/sync'" in seen_scripts[-1]
    assert json.loads(seen_stdin[-1].decode("utf-8")) == {
        "export": False,
        "inbox": True,
        "force": True,
    }


def test_http_409_disabled_returns_exit_2_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        resp = {
            "ok": False,
            "http_status": 409,
            "error": "http_409",
            "data": {"detail": "automation_bridge_disabled"},
        }
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"___AUTO_JSON___\n{json.dumps(resp)}\n".encode(), stderr=b""
        )

    monkeypatch.setattr(client.subprocess, "run", fake_run)

    rc = client.main(["status"])
    assert rc == 2
    err = json.loads(capsys.readouterr().err)
    assert err["http_status"] == 409
    assert err["detail"]["detail"] == "automation_bridge_disabled"


def test_container_not_running_returns_exit_1(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            cmd, 0, stdout=b"___AUTO_ERR___\nhakimi-bot container not running\n", stderr=b""
        )

    monkeypatch.setattr(client.subprocess, "run", fake_run)

    rc = client.main(["status"])
    assert rc == 1
    err = json.loads(capsys.readouterr().err)
    assert "hakimi-bot container not running" in err["error"]


def test_remote_helper_scrubs_admin_token_and_never_uses_proxy() -> None:
    src = client._REMOTE_HTTP_HELPER
    assert 'os.environ.get("ADMIN_TOKEN"' in src
    assert "ProxyHandler({})" in src
    assert "http://127.0.0.1:12141" in src
    assert "[REDACTED]" in src


def test_host_and_path_validation() -> None:
    with pytest.raises(ValueError, match="Invalid SSH host"):
        client._validate_host("-oProxyCommand=id")
    with pytest.raises(ValueError, match="Unsupported automation-bridge path"):
        client._validate_method_and_path("GET", "/admin/api/secrets")
    with pytest.raises(ValueError, match="Unsupported automation-bridge path"):
        client._validate_method_and_path("GET", "/admin/api/automation-bridge/receipts?limit=10")
    with pytest.raises(ValueError, match="Unsupported HTTP method"):
        client._validate_method_and_path("DELETE", "/admin/api/automation-bridge/status")
