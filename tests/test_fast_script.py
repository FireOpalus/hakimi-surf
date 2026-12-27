"""Exercise the real test launcher without recursively running pytest."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("xdist", "requested", "added"),
    [
        (True, ["-n", "2", "--dist=load"], []),
        (True, ["--numprocesses=4"], []),
        (False, [], []),
        (True, [], ["-n", "auto", "--dist=worksteal"]),
    ],
)
def test_fast_launcher_forwards_arguments_and_exit_status(tmp_path, xdist, requested, added):
    script = Path(__file__).parents[1] / "scripts" / "test_fast.sh"
    (tmp_path / "scripts").mkdir()
    shutil.copyfile(script, tmp_path / "scripts" / script.name)
    binaries = tmp_path / ".venv" / "bin"
    binaries.mkdir(parents=True)
    for name, body in (
        ("python", f"exit {0 if xdist else 1}"),
        ("pytest", 'printf "%s\\n" "$@"\nexit 5'),
    ):
        exe = binaries / name
        exe.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        exe.chmod(0o700)
    args = ["-q", *requested, "--basetemp", str(tmp_path / "with spaces"), "-k", "a or b"]
    result = subprocess.run(
        ["bash", "scripts/test_fast.sh", *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.stdout.splitlines() == [*added, *args], result.stderr
    assert result.returncode == 5
