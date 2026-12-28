#!/usr/bin/env python3
"""Local-first CLI client for hakimi-surf's Automation Bridge admin API on DX4600.

Connects from Mac to DX4600 (with automatic fast fallback: DX4600 ->
dx4600-tailscale -> DX4600-remote) via
a SINGLE batched SSH command that invokes hakimi-bot's loopback HTTP API
(`http://127.0.0.1:12141/admin/api/automation-bridge/*`) inside the container.

Security invariants:
- Zero third-party dependencies (Python 3.9+ stdlib only).
- Reads `ADMIN_TOKEN` strictly inside the remote `hakimi-bot` container's own
  process environment (`os.environ["ADMIN_TOKEN"]`).
- NEVER stores any token on Mac, NEVER passes tokens in CLI args or shell text,
  and NEVER prints tokens to stdout or stderr.
- Request bodies (for `ingest` / `sync`) travel over SSH stdin directly into
  `docker exec -i` so payloads never appear in remote process argv or temp files.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_HOSTS: tuple[str, ...] = ("DX4600", "dx4600-tailscale", "DX4600-remote")
DEFAULT_CONNECT_TIMEOUT = 3
DEFAULT_COMMAND_TIMEOUT = 30
MAX_INGEST_BYTES = 256 * 1024  # 256 KiB ceiling matching AutomationBridge

_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_SAFE_PATH_RE = re.compile(
    r"^/admin/api/automation-bridge/(?:export|ingest|status|receipts|receipts/query|sync)$"
)

# Executed strictly inside the running hakimi-bot container.
# Reads ADMIN_TOKEN from container os.environ and request body from stdin.
_REMOTE_HTTP_HELPER = r"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

ALLOWED_METHODS = {"GET", "POST"}
ALLOWED_PATH_RE = re.compile(
    r"^/admin/api/automation-bridge/(?:export|ingest|status|receipts|receipts/query|sync)$"
)


def scrub(text, secret):
    if not text:
        return ""
    out = str(text)
    if secret and len(secret) >= 6:
        out = out.replace(secret, "[REDACTED]")
    out = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{6,}", "Bearer [REDACTED]", out)
    return out


method = sys.argv[1] if len(sys.argv) > 1 else ""
path = sys.argv[2] if len(sys.argv) > 2 else ""

if method not in ALLOWED_METHODS or not ALLOWED_PATH_RE.fullmatch(path):
    print(json.dumps({"ok": False, "http_status": 0, "error": "invalid_method_or_path"}))
    sys.exit(0)

token = os.environ.get("ADMIN_TOKEN", "").strip()
if not token:
    print(
        json.dumps(
            {"ok": False, "http_status": 0, "error": "admin_token_unavailable_in_container"}
        )
    )
    sys.exit(0)

body_bytes = sys.stdin.buffer.read() if method == "POST" else None
if body_bytes is not None and len(body_bytes) == 0:
    body_bytes = b"{}"

url = f"http://127.0.0.1:12141{path}"
headers = {
    "Authorization": f"Bearer {token}",
    "Accept": "application/json",
}
if method == "POST":
    headers["Content-Type"] = "application/json"

req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

try:
    with opener.open(req, timeout=20) as resp:
        raw = resp.read(512 * 1024).decode("utf-8", "replace")
        raw = scrub(raw, token)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"raw": raw[:2000]}
        print(
            json.dumps(
                {"ok": True, "http_status": int(resp.status), "data": data},
                ensure_ascii=False,
            )
        )
except urllib.error.HTTPError as exc:
    try:
        err_raw = exc.read(64 * 1024).decode("utf-8", "replace")
    except Exception:
        err_raw = ""
    err_raw = scrub(err_raw, token)
    try:
        err_data = json.loads(err_raw) if err_raw else {}
    except json.JSONDecodeError:
        err_data = {"detail": err_raw[:500]}
    print(
        json.dumps(
            {
                "ok": False,
                "http_status": int(exc.code),
                "error": f"http_{exc.code}",
                "data": err_data,
            },
            ensure_ascii=False,
        )
    )
except Exception as exc:
    print(
        json.dumps(
            {
                "ok": False,
                "http_status": 0,
                "error": scrub(f"request_failed: {type(exc).__name__}: {exc}", token),
            },
            ensure_ascii=False,
        )
    )
"""


def _validate_host(host: str) -> str:
    cleaned = host.strip()
    if not cleaned or not _HOST_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid SSH host: {host!r}")
    return cleaned


def _validate_method_and_path(method: str, path: str) -> tuple[str, str]:
    if method not in ("GET", "POST"):
        raise ValueError(f"Unsupported HTTP method: {method!r}")
    if not _SAFE_PATH_RE.fullmatch(path):
        raise ValueError(f"Unsupported automation-bridge path: {path!r}")
    return method, path


def validate_ingest_payload(raw_text: str) -> bytes:
    """Validate inbox JSON locally before transmitting over SSH stdin."""
    encoded = raw_text.encode("utf-8")
    if len(encoded) > MAX_INGEST_BYTES:
        raise ValueError(f"Ingest payload exceeds {MAX_INGEST_BYTES} bytes ({len(encoded)} bytes)")
    try:
        obj = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON payload: {exc.msg} (line {exc.lineno})") from exc

    if not isinstance(obj, dict):
        raise ValueError("Ingest payload must be a JSON object")
    if obj.get("schema_version") != 1:
        raise ValueError("Ingest payload must include schema_version=1")
    items = obj.get("items")
    if not isinstance(items, list):
        raise ValueError("Ingest payload must include an 'items' list")
    if len(items) > 20:
        raise ValueError(f"Ingest payload cannot contain more than 20 items (got {len(items)})")
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def build_remote_shell_command(method: str, path: str) -> str:
    """Build single batched SSH shell snippet invoking loopback API inside hakimi-bot."""
    method, path = _validate_method_and_path(method, path)
    helper_b64 = base64.b64encode(_REMOTE_HTTP_HELPER.encode("utf-8")).decode("ascii")
    return (
        "set -u\n"
        "BOT_CONTAINER=\"$(docker ps --format '{{.Names}}\t{{.State}}' 2>/dev/null | "
        'awk -F\'\\t\' \'$2=="running" && ($1=="hakimi-bot" || '
        "$1 ~ /^hakimi-surf-hakimi-bot-[0-9]+$/ || $1 ~ /^hakimi-bot-[0-9]+$/) "
        "{print $1; exit}')\"\n"
        'if [ -z "$BOT_CONTAINER" ]; then\n'
        "  printf '___AUTO_ERR___\\nhakimi-bot container not running\\n'\n"
        "  exit 0\n"
        "fi\n"
        "printf '___AUTO_JSON___\\n'\n"
        f'docker exec -i "$BOT_CONTAINER" python3 -c '
        f"\"import base64,sys; exec(compile(base64.b64decode('{helper_b64}'), "
        f"'<auto_local>', 'exec'))\" '{method}' '{path}'\n"
    )


def parse_remote_response(stdout: str) -> dict[str, Any]:
    """Parse structured response marker from remote SSH stdout."""
    if "___AUTO_ERR___" in stdout:
        err_part = stdout.split("___AUTO_ERR___", 1)[1].strip()
        return {
            "ok": False,
            "http_status": 0,
            "error": err_part.splitlines()[0][:200] if err_part else "remote_error",
        }
    if "___AUTO_JSON___" not in stdout:
        return {"ok": False, "http_status": 0, "error": "missing_response_marker"}
    json_part = stdout.split("___AUTO_JSON___", 1)[1].strip()
    try:
        parsed = json.loads(json_part)
    except json.JSONDecodeError as exc:
        return {"ok": False, "http_status": 0, "error": f"invalid_remote_json: {exc.msg}"}
    if not isinstance(parsed, dict):
        return {"ok": False, "http_status": 0, "error": "non_object_remote_json"}
    return parsed


def invoke_bridge_api(
    method: str,
    path: str,
    *,
    body_bytes: bytes | None = None,
    hosts: tuple[str, ...] = DEFAULT_HOSTS,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
    command_timeout: int = DEFAULT_COMMAND_TIMEOUT,
) -> tuple[str, dict[str, Any], list[dict[str, str]]]:
    """Execute one batched SSH request with DX4600 -> dx4600-tailscale -> DX4600-remote fallback."""
    remote_cmd = build_remote_shell_command(method, path)
    attempts: list[dict[str, str]] = []
    stdin_bytes = body_bytes if body_bytes is not None else b""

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
                input=stdin_bytes,
                capture_output=True,
                timeout=max(int(command_timeout), int(connect_timeout) + 2),
                check=False,
            )
        except subprocess.TimeoutExpired:
            attempts.append({"host": host, "error": "timeout"})
            continue
        except OSError as exc:
            attempts.append({"host": host, "error": f"os_error: {exc.strerror or exc}"})
            continue

        out_text = res.stdout.decode("utf-8", "replace")
        err_text = res.stderr.decode("utf-8", "replace")
        if res.returncode == 0 and ("___AUTO_JSON___" in out_text or "___AUTO_ERR___" in out_text):
            return host, parse_remote_response(out_text), attempts

        err_lines = err_text.strip().splitlines()
        reason = err_lines[-1][:160] if err_lines else f"exit_code={res.returncode}"
        attempts.append({"host": host, "error": reason})

    detail = "; ".join(f"{a['host']}: {a['error']}" for a in attempts)
    raise RuntimeError(f"SSH request failed for all hosts ({detail})")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Direct local-first CLI for hakimi-surf Automation Bridge on DX4600 "
            "(reads ADMIN_TOKEN strictly inside the remote container)."
        ),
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
        help="Overall SSH timeout seconds (default: 30).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Output compact single-line JSON instead of indented JSON.",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("export", help="Fetch sanitized automation-export-v1.json payload (0 LLM).")

    p_ingest = sub.add_parser(
        "ingest",
        help="Submit AutomationInboxPayload JSON via --file or stdin.",
    )
    p_ingest.add_argument(
        "--file",
        default="-",
        help="Path to JSON file, or '-' to read from stdin (default: stdin).",
    )

    sub.add_parser("status", help="Fetch Automation Bridge status and config summary.")

    p_receipts = sub.add_parser("receipts", help="Fetch recent automation_inbox_receipts metadata.")
    p_receipts.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum receipts to fetch (1..100, default: 20).",
    )
    p_receipts.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Pagination offset (0..10000, default: 0).",
    )
    p_receipts.add_argument(
        "--kind",
        default="",
        help="Optional receipt kind filter (e.g. diary_summary, mc_strategy).",
    )
    p_receipts.add_argument(
        "--status",
        default="",
        help="Optional receipt status filter (e.g. applied, rejected, skipped, failed).",
    )

    p_sync = sub.add_parser("sync", help="Trigger Drive export and/or inbox sync on demand.")
    sync_grp = p_sync.add_mutually_exclusive_group()
    sync_grp.add_argument("--export-only", action="store_true", help="Only run Drive export sync.")
    sync_grp.add_argument("--inbox-only", action="store_true", help="Only run Drive inbox poll.")
    p_sync.add_argument(
        "--force",
        action="store_true",
        help="Force export/poll even if unchanged or within interval.",
    )

    return parser


def _dump_json(data: Any, *, compact: bool) -> str:
    if compact:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(data, ensure_ascii=False, indent=2)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    hosts: tuple[str, ...] = (args.host,) if args.host else DEFAULT_HOSTS

    body_bytes: bytes | None = None
    if args.command == "export":
        method, path = "GET", "/admin/api/automation-bridge/export"
    elif args.command == "status":
        method, path = "GET", "/admin/api/automation-bridge/status"
    elif args.command == "receipts":
        limit = max(1, min(100, int(args.limit)))
        offset = max(0, min(10_000, int(args.offset)))
        method, path = "POST", "/admin/api/automation-bridge/receipts/query"
        query_body: dict[str, Any] = {"limit": limit, "offset": offset}
        if args.kind:
            query_body["kind"] = str(args.kind).strip()
        if args.status:
            query_body["status"] = str(args.status).strip()
        body_bytes = json.dumps(query_body, ensure_ascii=False).encode("utf-8")
    elif args.command == "sync":
        method, path = "POST", "/admin/api/automation-bridge/sync"
        payload: dict[str, Any] = {
            "export": not args.inbox_only,
            "inbox": not args.export_only,
        }
        if args.force:
            payload["force"] = True
        body_bytes = json.dumps(payload).encode("utf-8")
    elif args.command == "ingest":
        method, path = "POST", "/admin/api/automation-bridge/ingest"
        try:
            if args.file == "-":
                raw_text = sys.stdin.read()
            else:
                raw_text = Path(args.file).read_text(encoding="utf-8")
            body_bytes = validate_ingest_payload(raw_text)
        except (OSError, ValueError) as exc:
            err = {"ok": False, "error": f"invalid_ingest_input: {exc}"}
            print(_dump_json(err, compact=args.compact), file=sys.stderr)
            return 2
    else:
        err = _dump_json({"ok": False, "error": "unknown_command"}, compact=args.compact)
        print(err, file=sys.stderr)
        return 2

    try:
        ssh_host, resp, attempts = invoke_bridge_api(
            method,
            path,
            body_bytes=body_bytes,
            hosts=hosts,
            connect_timeout=args.connect_timeout,
            command_timeout=args.command_timeout,
        )
    except Exception as exc:
        err = {"ok": False, "error": str(exc)}
        print(_dump_json(err, compact=args.compact), file=sys.stderr)
        return 1

    if resp.get("ok"):
        print(_dump_json(resp.get("data"), compact=args.compact))
        return 0

    status_code = int(resp.get("http_status") or 0)
    err_out = {
        "ok": False,
        "ssh_host": ssh_host,
        "http_status": status_code,
        "error": resp.get("error", "request_failed"),
        "detail": resp.get("data"),
    }
    if attempts:
        err_out["fallback_attempts"] = attempts
    print(_dump_json(err_out, compact=args.compact), file=sys.stderr)
    if 400 <= status_code < 500:
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
