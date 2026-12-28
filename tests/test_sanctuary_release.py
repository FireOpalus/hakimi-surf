"""Exercise the shipped release code with synthetic gitlinks and file-only remotes."""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "scripts/release.sh"
ARCHIVE = ROOT / "scripts/archive_release.sh"
CLIENT = "clients/sanctuary"


def _env(**extra: str) -> dict[str, str]:
    return {
        **os.environ,
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_SSH_COMMAND": "false",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        **extra,
    }


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=_env(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init(repo: Path) -> Path:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "sentinel").write_text(repo.name)
    _git(repo, "add", "sentinel")
    _git(repo, "commit", "-qm", "seed")
    return repo


def _pin(parent: Path, path: str, sha: str, url: str | None, name: str = "mac") -> None:
    if url is not None:
        for key, value in (("path", path), ("url", url)):
            _git(parent, "config", "-f", ".gitmodules", f"submodule.{name}.{key}", value)
        _git(parent, "add", ".gitmodules")
    _git(parent, "update-index", "--add", "--cacheinfo", f"160000,{sha},{path}")
    _git(parent, "commit", "-qm", "pin " + path)


def _archive(parent: Path, context: str) -> set[str]:
    blob = subprocess.run(
        [str(ARCHIVE), "HEAD", context],
        cwd=parent,
        env=_env(),
        capture_output=True,
        check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
        return {Path(name).as_posix() for name in archive.getnames()}


def _sync(parent: Path) -> subprocess.CompletedProcess[str]:
    # The actual remote pre-deploy Git section, ending before any service actions.
    script = RELEASE.read_text().split("<<'REMOTE_DEPLOY_EOF'\n", 1)[1]
    commands = script.split('echo "=== [2/4]', 1)[0]
    assert "docker " not in commands and "git submodule update" in commands
    return subprocess.run(
        ["bash", "-s", "--", str(parent), "main", "", "0", "", "", "0", "0", "0", "0"],
        cwd=parent,
        input=commands,
        env=_env(),
        capture_output=True,
        text=True,
    )


def _check(parent: Path, *, dry: bool = False) -> subprocess.CompletedProcess[str]:
    # Invoke just the preflight function. No shipping, pushes, submodule add or SSH.
    script, invocation = RELEASE.read_text().rsplit('\nmain "$@"', 1)
    assert not invocation.strip()
    snippet = "\nDRY_RUN=" + str(int(dry)) + '\ncollect_submodules_bottom_up "."\n'
    snippet += 'printf "server roots=%s\\n" "${SUBMODULE_LIST[*]-}"\n'
    return subprocess.run(
        ["bash", "-s"],
        input=script + snippet,
        cwd=parent,
        env=_env(HAKIMI_REPO_ROOT=str(parent)),
        capture_output=True,
        text=True,
    )


def test_safe_archive_handles_regular_tree_gitlink_and_unavailable_checkout(tmp_path: Path) -> None:
    root = _init(tmp_path / "root")
    (root / "clients/other").mkdir(parents=True)
    (root / "clients/other/server.txt").write_text("keep")
    (root / "admin").mkdir()
    (root / "admin/index.html").write_text("keep")
    _git(root, "add", "clients", "admin")
    _git(root, "commit", "-qm", "server")
    _pin(root, CLIENT, "a" * 40, str(tmp_path / "never-clone"))
    listing = _archive(root, ".")
    assert CLIENT not in listing and "clients/other/server.txt" in listing
    assert not (root / CLIENT).exists()
    assert "index.html" in _archive(root, "admin")
    assert "sanctuary" not in _archive(root, "clients")
    assert "clients/sanctuary/" in (ROOT / ".dockerignore").read_text().splitlines()
    _git(root, "rm", "--cached", CLIENT)
    (root / CLIENT).mkdir(exist_ok=True)
    (root / CLIENT / "unrelated.swift").write_text("don't ship")
    _git(root, "add", CLIENT)
    _git(root, "commit", "-qm", "ordinary directory")
    for context in (".", "./", "clients", "./clients/"):
        listing = _archive(root, context)
        assert not any("sanctuary" in name or name.endswith(".swift") for name in listing)
        assert any(name.endswith("server.txt") for name in listing)
    for context in (CLIENT, "./" + CLIENT + "/", "clients//sanctuary", "clients/./sanctuary"):
        result = subprocess.run(
            [str(ARCHIVE), "HEAD", context], cwd=root, env=_env(), capture_output=True
        )
        assert result.returncode and not result.stdout


@pytest.mark.parametrize("with_server", [False, True])
def test_remote_git_section_skips_unreachable_mac_and_syncs_server(
    tmp_path: Path, with_server: bool
) -> None:
    source = _init(tmp_path / "source")
    _pin(source, CLIENT, "a" * 40, str(tmp_path / "missing"))
    if with_server:
        nested = _init(tmp_path / "nested")
        module = _init(tmp_path / "server")
        _pin(module, "child", _git(nested, "rev-parse", "HEAD"), str(nested), "child")
        _pin(source, "service module", _git(module, "rev-parse", "HEAD"), str(module), "service")
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", "--no-recurse-submodules", str(source), str(checkout))
    _git(checkout, "config", "submodule.recurse", "true")
    _pin(source, CLIENT, "b" * 40, str(tmp_path / "missing"))
    result = _sync(checkout)
    assert result.returncode == 0, result.stderr
    assert _git(checkout, "rev-parse", "HEAD") == _git(source, "rev-parse", "HEAD")
    assert not (checkout / CLIENT / ".git").exists()
    assert "submodule.mac.url" not in _git(checkout, "config", "--local", "--list")
    if with_server:
        child = checkout / "service module/child/sentinel"
        assert child.read_text() == "nested"
        child.write_text("uncommitted")
        _git(checkout, "config", "submodule.service.ignore", "all")
        blocked = _sync(checkout)
        assert blocked.returncode and "未提交" in blocked.stderr
        assert child.read_text() == "uncommitted"


def test_preexisting_mac_checkout_never_synced_or_cleaned_on_server(tmp_path: Path) -> None:
    root = _init(tmp_path / "source")
    local = _init(tmp_path / "local")
    _pin(root, CLIENT, _git(local, "rev-parse", "HEAD"), str(local))
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", "--no-recurse-submodules", str(root), str(checkout))
    _git(checkout, "submodule", "update", "--init", "--", CLIENT)
    (checkout / CLIENT / "sentinel").write_text("private edited file")
    _pin(root, CLIENT, "b" * 40, str(tmp_path / "missing"))
    result = _sync(checkout)
    assert result.returncode == 0, result.stderr
    assert (checkout / CLIENT / "sentinel").read_text() == "private edited file"
    assert _git(checkout, "config", "submodule.mac.url") == str(local)
    assert _git(checkout / CLIENT, "rev-parse", "HEAD") == _git(local, "rev-parse", "HEAD")


def test_local_preflight_checks_published_origin_never_plans_mac(tmp_path: Path) -> None:
    root = _init(tmp_path / "root")
    client = _init(root / CLIENT)
    origin = tmp_path / "mac.git"
    _git(tmp_path, "clone", "--bare", "-q", str(client), str(origin))
    _git(root, "remote", "add", "origin", str(tmp_path / "root.git"))
    _git(client, "remote", "add", "origin", str(origin))
    _git(client, "fetch", "-q", "origin")
    first = _git(client, "rev-parse", "HEAD")
    _pin(root, CLIENT, first, "../mac.git", name="arbitrary-name")
    for dry in (True, False):
        check = _check(root, dry=dry)
        assert check.returncode == 0, check.stderr
        assert "server roots=" + CLIENT not in check.stdout
    (client / "sentinel").write_text("local-only")
    assert "未提交" in _check(root).stderr
    _git(client, "commit", "-qam", "unpublished")
    assert "未对齐" in _check(root).stderr
    second = _git(client, "rev-parse", "HEAD")
    _pin(root, CLIENT, second, "../mac.git", name="arbitrary-name")
    assert "悬空 gitlink" in _check(root, dry=True).stderr
    # Deliberately stale tracking refs cannot authorize a parent push.
    _git(client, "update-ref", "refs/remotes/origin/main", second)
    assert "悬空 gitlink" in _check(root).stderr
    _git(origin, "fetch", "-q", str(client), "main:refs/heads/main")
    check = _check(root)
    assert check.returncode == 0, check.stderr
    _git(client, "checkout", "--detach", "-q", first)
    _pin(root, CLIENT, first, "../mac.git", name="arbitrary-name")
    assert _check(root).returncode == 0  # Pinned ancestor of a published branch.
    _git(client, "remote", "set-url", "origin", str(tmp_path / "another.git"))
    assert "不一致" in _check(root).stderr


@pytest.mark.parametrize("declared", [False, True])
def test_orphan_or_uninitialized_client_gitlink_blocks_preflight(
    tmp_path: Path, declared: bool
) -> None:
    root = _init(tmp_path / "root")
    _pin(root, CLIENT, "c" * 40, str(tmp_path / "unused") if declared else None)
    result = _check(root, dry=True)
    assert result.returncode != 0 and CLIENT in result.stderr
    assert ("未初始化" if declared else "未登记") in result.stderr
