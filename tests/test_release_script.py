"""Tests for scripts/release.sh local verification, bottom-up push, and single-SSH ops."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE_SH = REPO_ROOT / "scripts" / "release.sh"


def _run_release(
    *args: str,
    env_extra: dict[str, str] | None = None,
    cwd: Path = REPO_ROOT,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(RELEASE_SH), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _git(repo: Path, *args: str, allow_file_protocol: bool = False) -> str:
    cmd = ["git"]
    if allow_file_protocol:
        cmd.extend(["-c", "protocol.file.allow=always"])
    cmd.extend(["-C", str(repo), *args])
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "test-bot")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "test-bot")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo_with_bare_origin(base: Path, name: str) -> tuple[Path, Path]:
    bare = base / f"{name}.git"
    work = base / name
    bare.mkdir(parents=True)
    work.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(bare)],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(bare))
    (work / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", f"init {name}")
    _git(work, "push", "-u", "origin", "main")
    return work, bare


def test_release_script_syntax_executable_and_bash32_compat() -> None:
    assert RELEASE_SH.is_file()
    assert os.access(RELEASE_SH, os.X_OK), "scripts/release.sh must be executable"

    proc = subprocess.run(
        ["bash", "-n", str(RELEASE_SH)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout

    text = RELEASE_SH.read_text(encoding="utf-8")
    # Keep script compatible with macOS /bin/bash 3.2 (no Bash 4+ syntax outside remote heredocs).
    local_part = text.split("<<'REMOTE_DEPLOY_EOF'", 1)[0]
    for forbidden in ("declare -A", "mapfile ", "readarray ", "|&"):
        assert forbidden not in local_part, f"Bash 4+ syntax {forbidden!r} found in local section"
    # Bash 3.2 treats UTF-8 lead bytes after unbraced $var as part of the identifier name.
    bad_vars = re.findall(r"\$[A-Za-z0-9_]+[^\x00-\x7f]", text)
    assert bad_vars == [], f"Unbraced shell variables before non-ASCII chars: {bad_vars}"


def test_release_script_help_and_strict_cli_validation() -> None:
    help_res = _run_release("--help")
    assert help_res.returncode == 0
    for token in ("check", "push", "deploy", "ship", "status", "inspect", "rollback"):
        assert token in help_res.stdout

    bad_cases = [
        ("unknown-cmd",),
        ("deploy", "plugin:unknown"),
        ("deploy", "plugin:telegram;id"),
        ("deploy", "plugins:weather,"),
        ("deploy", "pull-only", "engine"),
        ("deploy", "--host", "-oProxyCommand=id"),
        ("deploy", "--host", "host;rm"),
        ("deploy", "--branch", "main..evil"),
        ("deploy", "--logs", "-1"),
        ("deploy", "--logs", "abc"),
        ("status", "--since", "15x"),
        ("status", "--service", "evil;id"),
        ("rollback",),
        ("rollback", "auto"),
        ("rollback", "worker"),
        ("check", "unexpected-arg"),
        ("push", "unexpected-arg"),
    ]
    for argv in bad_cases:
        res = _run_release(*argv)
        assert res.returncode == 2, (
            f"Expected exit 2 for {argv}, got {res.returncode}: {res.stderr}"
        )


def test_release_script_target_normalization_and_dry_run() -> None:
    res_default = _run_release("deploy", "--dry-run")
    assert res_default.returncode == 0, res_default.stderr
    assert "主服务部署   : auto" in res_default.stdout
    assert "[DRY-RUN]" in res_default.stdout

    res_order = _run_release("deploy", "--dry-run", "admin", "engine")
    assert res_order.returncode == 0, res_order.stderr
    assert "主服务部署   : all" in res_order.stdout

    res_combo = _run_release(
        "deploy",
        "--dry-run",
        "engine",
        "plugin:tg",
        "plugins:minecraft,telegram,minecraft",
        "worker",
        "--daemon-reload",
        "--logs",
        "40",
    )
    assert res_combo.returncode == 0, res_combo.stderr
    assert "主服务部署   : engine" in res_combo.stdout
    assert "插件部署     : telegram,minecraft" in res_combo.stdout
    assert "Colab Worker : 重启 (daemon-reload=1)" in res_combo.stdout
    assert "验收日志行数 : 40" in res_combo.stdout

    res_all_plugins = _run_release("deploy", "--dry-run", "plugins", "plugin:weather")
    assert res_all_plugins.returncode == 0, res_all_plugins.stderr
    assert "插件部署     : all" in res_all_plugins.stdout

    res_status = _run_release(
        "status", "--dry-run", "--service", "mc", "--logs", "45", "--errors-only", "--since", "30m"
    )
    assert res_status.returncode == 0, res_status.stderr
    assert "hakimi-plugin-minecraft" in res_status.stdout
    assert "lines=45" in res_status.stdout
    assert "errors_only=1" in res_status.stdout
    assert "since=30m" in res_status.stdout

    res_rb = _run_release("rollback", "--dry-run", "engine", "plugin:telegram")
    assert res_rb.returncode == 0, res_rb.stderr
    assert "主服务回滚 : engine" in res_rb.stdout
    assert "插件回滚   : telegram" in res_rb.stdout


def test_release_script_push_bottom_up_and_safety_guards(tmp_path: Path) -> None:
    """Test real 3-tier submodule push ordering, detached HEAD handling, and safety guards."""
    qq_seed, qq_bare = _init_repo_with_bare_origin(tmp_path, "qq")
    weather_seed, weather_bare = _init_repo_with_bare_origin(tmp_path, "weather")
    modules_seed, modules_bare = _init_repo_with_bare_origin(tmp_path, "modules")
    root_seed, root_bare = _init_repo_with_bare_origin(tmp_path, "root")

    # Wire Level 2 into Level 1 (modules)
    _git(modules_seed, "submodule", "add", str(qq_bare), "platforms/qq", allow_file_protocol=True)
    _git(
        modules_seed,
        "submodule",
        "add",
        str(weather_bare),
        "platforms/weather",
        allow_file_protocol=True,
    )
    _git(modules_seed, "commit", "-m", "add platform submodules")
    _git(modules_seed, "push", "origin", "main")

    # Wire Level 1 into Root
    _git(
        root_seed,
        "submodule",
        "add",
        str(modules_bare),
        "src/hakimi/modules",
        allow_file_protocol=True,
    )
    (root_seed / ".gitignore").write_text("/开发手册.md\n", encoding="utf-8")
    _git(root_seed, "add", ".gitignore")
    _git(root_seed, "commit", "-m", "add modules submodule and gitignore")
    _git(root_seed, "push", "origin", "main")

    # Fresh clone simulating developer Mac workspace (submodules initialized as detached HEAD)
    dev_root = tmp_path / "dev"
    subprocess.run(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "clone",
            "--recurse-submodules",
            str(root_bare),
            str(dev_root),
        ],
        check=True,
        capture_output=True,
    )
    env = {"HAKIMI_REPO_ROOT": str(dev_root)}

    # Untouched local handbook should be ignored cleanly.
    (dev_root / "开发手册.md").write_text("# local only\n", encoding="utf-8")
    clean_dry = _run_release("push", "--dry-run", env_extra=env)
    assert clean_dry.returncode == 0, clean_dry.stderr
    assert "detached" in clean_dry.stdout

    # Guard 1: forcibly staging 开发手册.md must be blocked.
    _git(dev_root, "add", "-f", "开发手册.md")
    blocked_handbook = _run_release("push", "--dry-run", env_extra=env)
    assert blocked_handbook.returncode != 0
    assert "开发手册.md" in blocked_handbook.stderr
    _git(dev_root, "rm", "--cached", "开发手册.md")

    # Guard 2: dirty submodule blocks push.
    dev_qq = dev_root / "src/hakimi/modules/platforms/qq"
    dev_modules = dev_root / "src/hakimi/modules"
    _git(dev_qq, "checkout", "main")
    (dev_qq / "feature.py").write_text("x = 1\n", encoding="utf-8")
    blocked_dirty = _run_release("push", "--dry-run", env_extra=env)
    assert blocked_dirty.returncode != 0
    assert "platforms/qq" in blocked_dirty.stderr

    # Guard 3: committing in Level 2 without updating Level 1 pointer blocks push.
    _git(dev_qq, "add", "feature.py")
    _git(dev_qq, "commit", "-m", "feat: qq change")
    blocked_pin = _run_release("push", "--dry-run", env_extra=env)
    assert blocked_pin.returncode != 0
    assert "未提交改动" in blocked_pin.stderr or "子模块指针未对齐" in blocked_pin.stderr

    # Update Level 1 and Root pointers properly (keep weather untouched at detached HEAD).
    _git(dev_modules, "checkout", "main")
    _git(dev_modules, "add", "platforms/qq")
    _git(dev_modules, "commit", "-m", "bump qq pointer")

    _git(dev_root, "add", "src/hakimi/modules")
    _git(dev_root, "commit", "-m", "bump modules pointer")

    # Dry-run should plan bottom-up pushes for qq -> modules -> root and skip detached weather.
    plan = _run_release("push", "--dry-run", env_extra=env)
    assert plan.returncode == 0, plan.stderr
    idx_qq = plan.stdout.index("git -C src/hakimi/modules/platforms/qq push origin main")
    idx_mod = plan.stdout.index("git -C src/hakimi/modules push origin main")
    idx_root = plan.stdout.index("git -C . push origin main")
    assert idx_qq < idx_mod < idx_root
    assert "platforms/weather" in plan.stdout
    assert "无需推送" in plan.stdout

    # Real push against local bare origins must update all 3 repos bottom-up.
    pushed = _run_release("push", env_extra=env)
    assert pushed.returncode == 0, pushed.stderr
    assert _git(qq_bare, "rev-parse", "refs/heads/main") == _git(dev_qq, "rev-parse", "HEAD")
    assert _git(modules_bare, "rev-parse", "refs/heads/main") == _git(
        dev_modules, "rev-parse", "HEAD"
    )
    assert _git(root_bare, "rev-parse", "refs/heads/main") == _git(dev_root, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("argv", "expected_host", "expected_marker"),
    [
        (
            ("deploy", "--no-rev-check", "engine", "plugin:minecraft", "worker"),
            "tencent-cloud-KR",
            "bash scripts/deploy_prod.sh",
        ),
        (
            ("status", "--service", "bot", "--logs", "20", "--errors-only", "--since", "15m"),
            "tencent-cloud-KR",
            "=== [1/5] Git 版本与子模块对齐 ===",
        ),
        (
            ("rollback", "engine", "plugin:telegram"),
            "tencent-cloud-KR",
            "ROLLBACK_VERIFIED_OK",
        ),
    ],
)
def test_release_script_remote_ops_use_single_ssh_invocation(
    tmp_path: Path,
    argv: tuple[str, ...],
    expected_host: str,
    expected_marker: str,
) -> None:
    """Verify deploy/status/rollback each use strictly one ssh call with safe positional args."""
    log_file = tmp_path / "ssh_calls.jsonl"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_ssh = fake_bin / "ssh"
    fake_ssh.write_text(
        f"""#!/usr/bin/env python3
import json, sys
record = {{"argv": sys.argv[1:], "stdin": sys.stdin.read()}}
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record, ensure_ascii=False) + "\\n")
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)

    env = {"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
    res = _run_release(*argv, env_extra=env)
    assert res.returncode == 0, res.stderr or res.stdout

    calls = [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(calls) == 1, f"Expected exactly 1 SSH call, got {len(calls)}"

    call = calls[0]
    ssh_argv: list[str] = call["argv"]
    assert expected_host in ssh_argv
    assert "bash" in ssh_argv and "-s" in ssh_argv and "--" in ssh_argv
    assert expected_marker in call["stdin"]
    # Remote script passed over stdin must itself have valid bash syntax.
    syntax = subprocess.run(
        ["bash", "-n"],
        input=call["stdin"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr
    assert re.search(r"set -euo pipefail", call["stdin"])


@pytest.mark.parametrize(
    ("argv", "expected_vars"),
    [
        (
            ("deploy", "--no-rev-check", "engine", "admin"),
            {
                "REMOTE_DIR": "/root/Document/hakimi-surf",
                "BRANCH": "main",
                "EXPECTED_REV": "",
                "SKIP_PULL": "0",
                "PROD_MODE": "all",
                "PLUGINS_CSV": "",
                "RESTART_WORKER": "0",
                "DAEMON_RELOAD": "0",
                "DEPLOY_VOICE_GW": "0",
                "LOG_LINES": "25",
            },
        ),
        (
            ("deploy", "--no-rev-check", "plugin:telegram"),
            {
                "REMOTE_DIR": "/root/Document/hakimi-surf",
                "BRANCH": "main",
                "EXPECTED_REV": "",
                "SKIP_PULL": "0",
                "PROD_MODE": "",
                "PLUGINS_CSV": "telegram",
                "RESTART_WORKER": "0",
                "DAEMON_RELOAD": "0",
                "DEPLOY_VOICE_GW": "0",
                "LOG_LINES": "25",
            },
        ),
        (
            ("deploy", "--no-rev-check", "pull-only"),
            {
                "REMOTE_DIR": "/root/Document/hakimi-surf",
                "BRANCH": "main",
                "EXPECTED_REV": "",
                "SKIP_PULL": "0",
                "PROD_MODE": "",
                "PLUGINS_CSV": "",
                "RESTART_WORKER": "0",
                "DAEMON_RELOAD": "0",
                "DEPLOY_VOICE_GW": "0",
                "LOG_LINES": "25",
            },
        ),
        (
            ("status",),
            {
                "REMOTE_DIR": "/root/Document/hakimi-surf",
                "LOG_SERVICE": "hakimi-bot",
                "LOG_LINES": "30",
                "ERRORS_ONLY": "0",
                "SINCE": "",
            },
        ),
        (
            ("rollback", "engine"),
            {
                "REMOTE_DIR": "/root/Document/hakimi-surf",
                "PROD_MODE": "engine",
                "PLUGINS_CSV": "",
            },
        ),
        (
            ("rollback", "plugin:telegram"),
            {
                "REMOTE_DIR": "/root/Document/hakimi-surf",
                "PROD_MODE": "",
                "PLUGINS_CSV": "telegram",
            },
        ),
        (
            ("rollback", "--remote-dir", "/tmp/it's a $HOME;id dir", "admin"),
            {
                "REMOTE_DIR": "/tmp/it's a $HOME;id dir",
                "PROD_MODE": "admin",
                "PLUGINS_CSV": "",
            },
        ),
    ],
)
def test_release_script_ssh_shell_quoting_preserves_empty_and_special_args(
    tmp_path: Path,
    argv: tuple[str, ...],
    expected_vars: dict[str, str],
) -> None:
    """Simulate real OpenSSH space-joining + remote /bin/sh -c to prevent empty-arg shifts."""
    log_file = tmp_path / "ssh_calls.jsonl"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_ssh = fake_bin / "ssh"
    fake_ssh.write_text(
        f"""#!/usr/bin/env python3
import json, sys
record = {{"argv": sys.argv[1:], "stdin": sys.stdin.read()}}
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record, ensure_ascii=False) + "\\n")
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)

    env = {"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
    res = _run_release(*argv, env_extra=env)
    assert res.returncode == 0, res.stderr or res.stdout

    calls = [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(calls) == 1
    ssh_argv: list[str] = calls[0]["argv"]
    remote_stdin: str = calls[0]["stdin"]

    host_idx = ssh_argv.index("tencent-cloud-KR")
    remote_cmd = " ".join(ssh_argv[host_idx + 1 :])

    # Extract the real remote prelude (set -euo pipefail + positional arg bindings before cd).
    prelude = remote_stdin.split('cd "$REMOTE_DIR"', 1)[0]
    dump_lines = "\n".join(f'printf "%s=%s\\n" {name} "${{{name}}}"' for name in expected_vars)
    probe_script = f"{prelude}\n{dump_lines}\n"

    sim = subprocess.run(
        ["/bin/sh", "-c", remote_cmd],
        input=probe_script,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sim.returncode == 0, (
        f"Simulated remote SSH shell failed:\n{sim.stderr}\ncmd={remote_cmd}"
    )
    parsed = dict(line.split("=", 1) for line in sim.stdout.splitlines() if "=" in line)
    assert parsed == expected_vars
