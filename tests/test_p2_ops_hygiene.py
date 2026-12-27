"""P2-3b operational hygiene regressions: compose YAML anchors, dead CSS/routes, and scripts."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
from cryptography.fernet import Fernet
from pydantic import SecretStr

from hakimi.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if val.startswith('"') and val.endswith('"'):
        return json.loads(val)
    if val.startswith("'") and val.endswith("'"):
        return val[1:-1].replace("''", "'")
    if val.startswith("[") and val.endswith("]"):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            inner = val[1:-1].strip()
            if not inner:
                return []
            return [_parse_scalar(item) for item in inner.split(",")]
    if val == "true":
        return True
    if val == "false":
        return False
    if val in {"null", "~"}:
        return None
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if re.fullmatch(r"-?\d+\.\d+", val):
        return float(val)
    return val


def parse_compose_yaml(text: str) -> dict[str, Any]:
    """Minimal stdlib YAML subset parser with `&anchor` and `<<: *anchor` merge resolution."""
    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        lines.append((indent, stripped))

    anchors: dict[str, Any] = {}

    def _split_kv(line: str) -> tuple[str, str]:
        idx = line.find(":")
        assert idx > 0, f"Expected mapping key in line: {line!r}"
        return line[:idx].strip(), line[idx + 1 :].strip()

    def _parse_block(pos: int, base_indent: int) -> tuple[Any, int]:
        if pos >= len(lines):
            return {}, pos
        if lines[pos][1].startswith("- "):
            return _parse_seq(pos, base_indent)
        return _parse_map(pos, base_indent)

    def _parse_seq(pos: int, base_indent: int) -> tuple[list[Any], int]:
        items: list[Any] = []
        while pos < len(lines):
            indent, content = lines[pos]
            if indent < base_indent or not content.startswith("- "):
                break
            if indent > base_indent:
                raise AssertionError(f"Unexpected sequence indent {indent} at {content!r}")
            rest = content[2:].strip()
            pos += 1
            if (": " in rest or rest.endswith(":")) and not rest.startswith(('"', "'", "[")):
                k, v = _split_kv(rest)
                entry: dict[str, Any] = {}
                if v == "":
                    if pos < len(lines) and lines[pos][0] > indent:
                        entry[k], pos = _parse_block(pos, lines[pos][0])
                    else:
                        entry[k] = None
                else:
                    entry[k] = _parse_scalar(v)
                if pos < len(lines) and lines[pos][0] > indent:
                    sub, pos = _parse_map(pos, lines[pos][0])
                    entry.update(sub)
                items.append(entry)
            else:
                items.append(_parse_scalar(rest))
        return items, pos

    def _parse_map(pos: int, base_indent: int) -> tuple[dict[str, Any], int]:
        merged_from: list[dict[str, Any]] = []
        local: dict[str, Any] = {}
        while pos < len(lines):
            indent, content = lines[pos]
            if indent < base_indent:
                break
            if indent > base_indent or content.startswith("- "):
                break
            key, val = _split_kv(content)
            pos += 1
            if key == "<<":
                assert val.startswith("*"), f"Expected alias in merge key: {content!r}"
                ref = anchors[val[1:].strip()]
                assert isinstance(ref, dict)
                merged_from.append(ref)
                continue
            anchor_name: str | None = None
            if val.startswith("&"):
                parts = val.split(None, 1)
                anchor_name = parts[0][1:]
                val = parts[1] if len(parts) > 1 else ""
            if val == "":
                if pos < len(lines) and lines[pos][0] > indent:
                    parsed, pos = _parse_block(pos, lines[pos][0])
                else:
                    parsed = {}
            elif val.startswith("*"):
                parsed = anchors[val[1:].strip()]
            else:
                parsed = _parse_scalar(val)
            if anchor_name is not None:
                anchors[anchor_name] = parsed
            local[key] = parsed

        result: dict[str, Any] = {}
        for base in merged_from:
            result.update(base)
        result.update(local)
        return result, pos

    doc, _ = _parse_map(0, 0)
    return doc


def _expected_healthcheck(module_path: str) -> dict[str, Any]:
    return {
        "test": [
            "CMD",
            "python",
            "-c",
            (
                "import os,pathlib,sys\n"
                f"me=str(os.getpid());t=b'{module_path}'\n"
                "for p in pathlib.Path('/proc').iterdir():\n"
                " if p.name.isdigit() and p.name!=me:\n"
                "  try:\n"
                "   if t in (p/'cmdline').read_bytes():sys.exit(0)\n"
                "  except OSError:pass\n"
                "sys.exit(1)"
            ),
        ],
        "interval": "20s",
        "timeout": "5s",
        "retries": 3,
        "start_period": "5s",
    }


def _expected_service(
    module_path: str,
    *,
    image: str = "hakimi-plugin-common:latest",
    dockerfile: str = "plugins/Dockerfile",
    tmpfs: str = "/tmp:size=16m,mode=1777",
    cpus: float = 0.5,
    mem_limit: str = "128m",
    pids_limit: int = 32,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    env = {
        "HAKIMI_PLUGIN_WS_URL": "ws://hakimi-bot:12141/ws/plugin",
        "TZ": "Asia/Shanghai",
    }
    if extra_env:
        env.update(extra_env)
    return {
        "image": image,
        "build": {"context": ".", "dockerfile": dockerfile},
        "command": ["python", "-m", module_path],
        "env_file": [{"path": "./secrets/plugins.env", "required": False}],
        "environment": env,
        "depends_on": {"hakimi-bot": {"condition": "service_healthy"}},
        "read_only": True,
        "tmpfs": [tmpfs],
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "init": True,
        "cpus": cpus,
        "mem_limit": mem_limit,
        "pids_limit": pids_limit,
        "healthcheck": _expected_healthcheck(module_path),
        "restart": "unless-stopped",
        "logging": {"driver": "json-file", "options": {"max-size": "5m", "max-file": "2"}},
    }


def test_compose_plugins_yaml_anchor_equivalence_and_security() -> None:
    compose_path = REPO_ROOT / "compose.plugins.yaml"
    raw = compose_path.read_text(encoding="utf-8")

    # Anchor deduplication must actually be active and compact.
    assert "x-plugin-base: &plugin-base" in raw
    assert "<<: *plugin-base" in raw
    assert len(raw.splitlines()) < 130

    doc = parse_compose_yaml(raw)
    services = doc["services"]

    expected = {
        "hakimi-plugin-weather": _expected_service("plugins.weather.plugin_main"),
        "hakimi-plugin-minecraft": _expected_service(
            "plugins.minecraft.plugin_main",
            extra_env={"MC_BRAIN_ENABLED": "true"},
        ),
        "hakimi-plugin-bilibili": _expected_service("plugins.bilibili.plugin_main"),
        "hakimi-plugin-web-tools": _expected_service("plugins.web_tools.plugin_main"),
        "hakimi-plugin-doc-render": _expected_service(
            "plugins.doc_render.plugin_main",
            image="hakimi-plugin-doc-render:latest",
            dockerfile="plugins/doc_render/Dockerfile",
            tmpfs="/tmp:size=32m,mode=1777",
            cpus=1.0,
            mem_limit="384m",
            pids_limit=48,
        ),
        "hakimi-plugin-song-finder": _expected_service(
            "plugins.song_finder.plugin_main",
            image="hakimi-plugin-song-finder:latest",
            dockerfile="plugins/song_finder/Dockerfile",
            tmpfs="/tmp:size=128m,mode=1777",
            cpus=1.0,
            mem_limit="384m",
            pids_limit=64,
        ),
        "hakimi-plugin-telegram": _expected_service(
            "plugins.telegram.plugin_main",
            mem_limit="192m",
        ),
        "hakimi-plugin-hands": _expected_service(
            "plugins.hands.plugin_main",
            mem_limit="256m",
            extra_env={
                "HANDS_INBOX_DIR": "${HANDS_INBOX_DIR:-}",
                "HANDS_OUTBOX_DIR": "${HANDS_OUTBOX_DIR:-}",
            },
        ),
    }

    assert set(services) == set(expected)
    for name, expected_cfg in expected.items():
        actual_cfg = services[name]
        assert actual_cfg == expected_cfg, f"Resolved config drift in {name}"
        assert "volumes" not in actual_cfg, f"Host volumes forbidden on {name}"
        assert actual_cfg["read_only"] is True
        assert actual_cfg["cap_drop"] == ["ALL"]
        assert actual_cfg["security_opt"] == ["no-new-privileges:true"]
        assert actual_cfg["init"] is True
        # Compile healthcheck snippet to ensure valid Python syntax.
        compile(actual_cfg["healthcheck"]["test"][3], f"<{name}-hc>", "exec")


def test_dead_admin_css_classes_removed() -> None:
    css_all = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted((REPO_ROOT / "admin/src/css").glob("*.css"))
    )
    assert ".login-note" not in css_all
    assert ".module-region" not in css_all
    assert not re.search(r"^\.grow\s*\{", css_all, re.M)
    # Active dynamic classes remain present.
    for live_cls in (".grow-input", ".kpi-accent", ".pill-tg", ".pill-free", ".pill-vertex"):
        assert live_cls in css_all


def _collect_mounted_routes(routes: list[Any], prefix: str = "") -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for route in routes:
        if hasattr(route, "original_router"):
            sub_prefix = prefix + (
                getattr(getattr(route, "include_context", None), "prefix", "") or ""
            )
            out |= _collect_mounted_routes(route.original_router.routes, sub_prefix)
        else:
            path = prefix + (getattr(route, "path", "") or "")
            for method in getattr(route, "methods", None) or set():
                out.add((method, path))
    return out


async def test_removed_legacy_admin_routes_and_kept_live_routes(settings) -> None:
    token = "p2-ops-hygiene-test-token"
    app = create_app(
        settings.model_copy(update={"admin_token": SecretStr(token)}),
        start_workers=False,
    )
    mounted = _collect_mounted_routes(app.routes)

    removed = {
        ("GET", "/admin/api/providers"),
        ("PUT", "/admin/api/providers"),
        ("DELETE", "/admin/api/providers"),
        ("POST", "/admin/api/providers/credentials"),
        ("POST", "/admin/api/providers/session-policy"),
        ("PUT", "/admin/api/life/schedule"),
        ("DELETE", "/admin/api/life/schedule"),
    }
    assert mounted.isdisjoint(removed), f"Legacy routes still mounted: {mounted & removed}"

    must_keep = {
        ("GET", "/healthz"),
        ("GET", "/admin/api/dashboard"),
        ("GET", "/admin/api/global/providers"),
        ("PUT", "/admin/api/global/providers"),
        ("DELETE", "/admin/api/global/providers"),
        ("POST", "/admin/api/global/providers/credentials"),
        ("GET", "/admin/api/qq/privacy"),
        ("PUT", "/admin/api/qq/privacy"),
        ("POST", "/admin/api/qq/privacy"),
        ("PUT", "/admin/api/life/rhythm"),
        ("DELETE", "/admin/api/life/rhythm"),
        ("GET", "/admin/api/songs/inbox"),
        ("POST", "/admin/api/songs/inbox"),
        ("POST", "/admin/api/songs/ref-voices"),
        ("GET", "/admin/api/social-chat/{platform}/config"),
        ("DELETE", "/admin/api/moderation/mute/{user_id}"),
    }
    missing = must_keep - mounted
    assert not missing, f"Required live routes missing: {missing}"

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            for method, path in sorted(removed):
                resp = await client.request(method, path)
                assert resp.status_code == 404, f"{method} {path} returned {resp.status_code}"


def test_scripts_hygiene_package_delivery_removed_and_init_env_works(tmp_path: Path) -> None:
    assert not (REPO_ROOT / "scripts" / "package_delivery.py").exists()
    init_env = REPO_ROOT / "scripts" / "init_env.py"
    assert init_env.is_file()

    # Run init_env.py in an isolated copy to verify 0600 creation, valid Fernet key,
    # non-overwrite safety, and zero secret leakage to stdout/stderr.
    sandbox_scripts = tmp_path / "scripts"
    sandbox_scripts.mkdir()
    (sandbox_scripts / "init_env.py").write_text(init_env.read_text(encoding="utf-8"), "utf-8")
    (tmp_path / ".env.example").write_text(
        (REPO_ROOT / ".env.example").read_text(encoding="utf-8"), "utf-8"
    )

    first = subprocess.run(
        [sys.executable, str(sandbox_scripts / "init_env.py")],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    env_file = tmp_path / ".env"
    assert env_file.is_file()
    assert (os.stat(env_file).st_mode & 0o777) == 0o600
    generated = env_file.read_text(encoding="utf-8")
    assert "GENERATE_WITH_INIT_ENV" not in generated
    for key in (
        "HAKIMI_ENCRYPTION_KEY",
        "HAKIMI_ONEBOT_SECRET",
        "HAKIMI_ONEBOT_ACCESS_TOKEN",
        "HAKIMI_ONEBOT_WS_TOKEN",
    ):
        m = re.search(rf"^{key}=(.+)$", generated, re.M)
        assert m is not None and len(m.group(1)) >= 32
        assert m.group(1) not in first.stdout
        assert m.group(1) not in first.stderr
        if key == "HAKIMI_ENCRYPTION_KEY":
            Fernet(m.group(1).encode())

    # Second run must fail instead of overwriting an existing .env.
    second = subprocess.run(
        [sys.executable, str(sandbox_scripts / "init_env.py")],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode != 0
    assert env_file.read_text(encoding="utf-8") == generated
