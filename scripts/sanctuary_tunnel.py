#!/usr/bin/env python3
"""Foreground Mac companion tunnel. No local TCP listener or device credential."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import os
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import FrameType
from typing import BinaryIO

SOCKET = "companion.sock"
LOG = "tunnel.log"
LOCK = "tunnel.lock"
LOG_LIMIT = 256 * 1024
SSH = "/usr/bin/ssh"


class TunnelError(RuntimeError):
    """Unsafe local state or failed forward."""


def command(path: Path, host: str, *, ssh: str = SSH) -> list[str]:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", host):
        raise TunnelError("expected an SSH host alias")
    if not path.is_absolute() or re.search(r"[\s:%\\\[\]\x00]", str(path)):
        raise TunnelError("unsafe Unix socket path")
    if len(os.fsencode(path)) >= 104:  # Darwin sockaddr_un.sun_path includes the NUL.
        raise TunnelError("Unix socket path too long")
    options = (
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "ExitOnForwardFailure=yes",
        "StreamLocalBindMask=0177",
        "StreamLocalBindUnlink=no",
        "ControlMaster=no",
        "ControlPath=none",
        "ForkAfterAuthentication=no",
        "ForwardAgent=no",
        "ForwardX11=no",
        "PermitLocalCommand=no",
        "ConnectTimeout=10",
        "ServerAliveInterval=30",
        "ServerAliveCountMax=3",
        "LogLevel=ERROR",
    )
    args = [ssh, "-N", "-T"]
    for option in options:
        args.extend(("-o", option))
    return args + ["-L", f"{path}:127.0.0.1:12141", host]


def _private_file(path: Path) -> BinaryIO:
    flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise TunnelError(f"unsafe file: {path.name}")
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "ab", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def _socket_id(path: Path) -> tuple[int, int] | None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
        raise TunnelError("refusing to replace a non-socket or unowned socket")
    return st.st_dev, st.st_ino


def _remove_stale(path: Path) -> None:
    prior = _socket_id(path)
    if prior is None:
        return
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(0.5)
        if probe.connect_ex(str(path)) not in (errno.ECONNREFUSED, errno.ENOENT):
            raise TunnelError("socket is still in use")
    if _socket_id(path) == prior:
        path.unlink()


def _log(stream: BinaryIO, message: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S%z ") + message.rstrip() + "\n"
    data = line.encode("utf-8", "replace")
    if os.fstat(stream.fileno()).st_size + len(data) > LOG_LIMIT:
        stream.truncate(0)
    stream.write(data)


def _stop(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def _supervise(path: Path, args: list[str], log: BinaryIO, startup_seconds: float) -> int:
    stopped = 0

    def stop(signum: int, frame: FrameType | None) -> None:
        nonlocal stopped
        stopped = signum

    handlers = {
        sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    child: subprocess.Popen[bytes] | None = None
    bound: tuple[int, int] | None = None
    try:
        _log(log, "starting SSH forward")
        child = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
            umask=0o077,
        )
        assert child.stderr is not None
        deadline = time.monotonic() + startup_seconds
        # Drain stderr even when throttled. An unhealthy peer cannot flood disk or block ssh.
        reset_at = time.monotonic() + 60
        budget = 32 * 1024
        while not stopped:
            if bound is None and (identity := _socket_id(path)):
                bound = identity
                path.chmod(0o600, follow_symlinks=False)
                if _socket_id(path) != bound or stat.S_IMODE(path.lstat().st_mode) != 0o600:
                    raise TunnelError("socket permissions unavailable")
                _log(log, "ready on " + str(path))
            if bound is None and time.monotonic() >= deadline:
                raise TunnelError("SSH forward startup timed out")
            if select.select([child.stderr], [], [], 1.0 if bound else 0.05)[0]:
                data = os.read(child.stderr.fileno(), 4096)
                if not data:
                    try:
                        code = child.wait(timeout=1)
                    except subprocess.TimeoutExpired as exc:
                        raise TunnelError("SSH diagnostic channel closed") from exc
                    _log(log, f"SSH exited with status {code}")
                    return code if code > 0 else 1
                if time.monotonic() >= reset_at:
                    budget = 32 * 1024
                    reset_at = time.monotonic() + 60
                if budget > 0:
                    _log(log, "ssh: " + data[:budget].decode("utf-8", "replace"))
                    budget -= len(data)
                    if budget <= 0:
                        _log(log, "SSH diagnostics rate limited for this minute")
            elif child.poll() is not None:
                raise TunnelError("SSH exited unexpectedly")
        _log(log, f"stopping on signal {stopped}")
        return 0
    finally:
        try:
            if child is not None:
                _stop(child)
                if child.stderr:
                    child.stderr.close()
                # A child can bind and die between two readiness polls. Never remove
                # an active socket or another inode after a successful start.
                with contextlib.suppress(TunnelError, FileNotFoundError):
                    if bound is None:
                        _remove_stale(path)
                    elif _socket_id(path) == bound:
                        path.unlink()
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


def run(
    directory: Path, host: str = "DX4600", *, ssh: str = SSH, startup_seconds: float = 15
) -> int:
    path = directory / SOCKET
    args = command(path, host, ssh=ssh)
    directory.mkdir(mode=0o700, exist_ok=True)
    st = directory.lstat()
    if (
        not stat.S_ISDIR(st.st_mode)
        or st.st_uid != os.getuid()
        or stat.S_IMODE(st.st_mode) != 0o700
    ):
        raise TunnelError("expected a user-owned private directory (0700)")
    with _private_file(directory / LOCK) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise TunnelError("another companion tunnel is running") from exc
        # Keep the lock inode stable between runs, even on failure or concurrent starts.
        with _private_file(directory / LOG) as log:
            try:
                _remove_stale(path)
                return _supervise(path, args, log, startup_seconds)
            except (OSError, TunnelError) as exc:
                _log(log, f"failed: {exc}")
                raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path.home() / ".hakimi-companion")
    parser.add_argument("--host", default="DX4600", help="SSH host alias with pinned host key")
    args = parser.parse_args()
    try:
        return run(args.directory.expanduser(), args.host)
    except (OSError, TunnelError) as exc:
        print(f"companion tunnel: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
