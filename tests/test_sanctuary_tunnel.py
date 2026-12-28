"""Real Unix sockets and child processes. SSH is replaced by a local-only forwarder."""

from __future__ import annotations

import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn

from hakimi.app import create_app
from hakimi.config import Settings
from scripts import sanctuary_tunnel as tunnel
from tests.fakes import FakeGateway
from tests.test_sanctuary import AUTH, DEVICE, DIGEST

_FAKE = r"""
import os, select, socket, sys, time

args = sys.argv[1:]
path, address, port = args[args.index("-L")+1].split(":")
assert address == "127.0.0.1" and port == "12141" and args[-1] == "offline-test"
print("local test diagnostic", file=sys.stderr, flush=True)
mode = os.environ.get("FAKE_MODE")
if mode == "fail":
    sys.exit(23)
if mode == "timeout":
    time.sleep(10)
with socket.socket(socket.AF_UNIX) as server:
    server.bind(path)
    server.listen(4)
    if mode == "exit_on_bind":
        sys.exit(19)
    if mode == "flood":
        sys.stderr.buffer.write(b"diagnostics!" * 7000)
        sys.stderr.flush()
        time.sleep(0.1)
        sys.exit(42)
    while True:
        stream, _ = server.accept()
        with stream, socket.create_connection(("127.0.0.1",int(os.environ["TEST_PORT"]))) as target:
            while True:
                ready, _, _ = select.select([stream, target], [], [], 5)
                if not ready:
                    break
                chunk = ready[0].recv(16384)
                if not chunk:
                    break
                (target if ready[0] is stream else stream).sendall(chunk)
"""


@pytest.fixture
def directory() -> Iterator[Path]:
    # macOS has only 104 bytes for sun_path. Use the wrapper's short RAM-backed TMPDIR.
    with tempfile.TemporaryDirectory(prefix="hs-") as root:
        yield Path(root) / "device"


@pytest.fixture
def fake_ssh(directory: Path) -> Path:
    fake = directory.parent / "local-forward"
    fake.write_text("#!" + sys.executable + "\n" + _FAKE)
    fake.chmod(0o700)
    return fake


def _wait(test: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 8
    while not test():
        if time.monotonic() >= deadline:
            pytest.fail("local tunnel did not start")
        time.sleep(0.025)


@contextmanager
def _tunnel(directory: Path, fake: Path, port: int = 0) -> Iterator[subprocess.Popen[bytes]]:
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; from scripts.sanctuary_tunnel import run; "
            "sys.exit(run(Path(sys.argv[1]), 'offline-test', ssh=sys.argv[2]))",
            str(directory),
            str(fake),
        ],
        env={**os.environ, "TEST_PORT": str(port), "FAKE_MODE": "forward"},
        cwd=Path(__file__).parents[1],
    )
    log = directory / tunnel.LOG
    try:
        _wait(lambda: child.poll() is not None or (log.exists() and "ready on" in log.read_text()))
        assert child.poll() is None
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=7)


def test_ssh_arguments_do_not_open_tcp_listener_or_leak_a_token(directory: Path) -> None:
    path = directory / tunnel.SOCKET
    command = tunnel.command(path, "DX4600")
    assert command[-3:] == ["-L", f"{path}:127.0.0.1:12141", "DX4600"]
    assert {
        "-N",
        "-T",
        "BatchMode=yes",
        "StreamLocalBindMask=0177",
        "StreamLocalBindUnlink=no",
        "ControlPath=none",
        "StrictHostKeyChecking=yes",
        "ExitOnForwardFailure=yes",
    } <= set(command)
    assert DEVICE not in str(command) and "-g" not in command
    for host in ("-oProxyCommand=test", "bad host", "a:12141", ""):
        with pytest.raises(tunnel.TunnelError):
            tunnel.command(path, host)
    for bad in (Path("relative"), directory / "a:b", directory / ("雪" * 40), directory / "%r"):
        with pytest.raises(tunnel.TunnelError):
            tunnel.command(bad, "server")


@pytest.mark.parametrize(
    "unsafe", ["directory", "parent_link", "socket", "log_link", "lock_link", "hard_link"]
)
def test_refuse_unsafe_paths_without_touching_original(
    directory: Path, fake_ssh: Path, unsafe: str
) -> None:
    target = directory.parent / "original"
    target.write_bytes(b"untouched")
    target.chmod(0o644)
    if unsafe == "parent_link":
        directory.symlink_to(directory.parent, target_is_directory=True)
    else:
        directory.mkdir(mode=0o700)
        if unsafe == "directory":
            directory.chmod(0o755)
        elif unsafe == "socket":
            (directory / tunnel.SOCKET).write_bytes(b"file")
        elif unsafe == "hard_link":
            os.link(target, directory / tunnel.LOG)
        else:
            (directory / (tunnel.LOG if unsafe == "log_link" else tunnel.LOCK)).symlink_to(target)
    with pytest.raises((tunnel.TunnelError, OSError)):
        tunnel.run(directory, "offline-test", ssh=str(fake_ssh))
    assert target.read_bytes() == b"untouched"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    if unsafe == "socket":
        assert (directory / tunnel.SOCKET).read_bytes() == b"file"


def test_active_socket_survives_and_stale_socket_is_replaced(
    directory: Path, fake_ssh: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory.mkdir(mode=0o700)
    path = directory / tunnel.SOCKET
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen(1)
        with pytest.raises(tunnel.TunnelError, match="in use"):
            tunnel.run(directory, "offline-test", ssh=str(fake_ssh))
        assert path.is_socket()
    monkeypatch.setenv("FAKE_MODE", "fail")
    assert tunnel.run(directory, "offline-test", ssh=str(fake_ssh)) == 23
    assert not path.exists()
    assert "local test diagnostic" in (directory / tunnel.LOG).read_text()
    monkeypatch.setenv("FAKE_MODE", "exit_on_bind")
    assert tunnel.run(directory, "offline-test", ssh=str(fake_ssh)) == 19
    assert not path.exists()
    monkeypatch.setenv("FAKE_MODE", "timeout")
    with pytest.raises(tunnel.TunnelError, match="timed out"):
        tunnel.run(directory, "offline-test", ssh=str(fake_ssh), startup_seconds=0.2)
    assert "timed out" in (directory / tunnel.LOG).read_text()
    assert not path.exists()


def test_bounded_diagnostics_and_unexpected_exit_cleanup(
    directory: Path, fake_ssh: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory.mkdir(mode=0o700)
    log = directory / tunnel.LOG
    log.write_bytes(b"x" * tunnel.LOG_LIMIT)
    monkeypatch.setenv("FAKE_MODE", "flood")
    assert tunnel.run(directory, "offline-test", ssh=str(fake_ssh)) == 42
    assert "rate limited" in log.read_text() and "status 42" in log.read_text()
    assert log.stat().st_size < 40 * 1024
    assert not (directory / tunnel.SOCKET).exists()


def test_single_instance_cannot_delete_replacement_socket(directory: Path, fake_ssh: Path) -> None:
    path = directory / tunnel.SOCKET
    with socket.socket(socket.AF_UNIX) as replacement:
        with _tunnel(directory, fake_ssh) as child:
            with pytest.raises(tunnel.TunnelError, match="another"):
                tunnel.run(directory, "offline-test", ssh=str(fake_ssh))
            path.unlink()
            replacement.bind(str(path))
            replacement.listen(1)
            child.send_signal(signal.SIGHUP)
            assert child.wait(timeout=6) == 0
        assert path.is_socket()


def test_real_http_over_private_socket_to_local_surf(
    directory: Path, fake_ssh: Path, settings: Settings
) -> None:
    app = create_app(
        settings.model_copy(update={"sanctuary_device_sha256": DIGEST}),
        gateway_factory=FakeGateway,
        start_workers=False,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            log_config=None,
            access_log=False,
            ws="none",
            lifespan="on",
            loop="asyncio",
        )
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            _wait(lambda: server.started)
            path = directory / tunnel.SOCKET
            with _tunnel(directory, fake_ssh, listener.getsockname()[1]) as child:
                assert stat.S_IMODE(directory.stat().st_mode) == 0o700
                assert path.is_socket()
                for name in (tunnel.SOCKET, tunnel.LOCK, tunnel.LOG):
                    assert stat.S_IMODE((directory / name).stat().st_mode) == 0o600
                with httpx.Client(
                    transport=httpx.HTTPTransport(uds=str(path)),
                    timeout=3,
                    base_url="http://localhost/companion/v1/",
                ) as client:
                    assert client.get("status").status_code == 401
                    response = client.get("status", headers=AUTH)
                    assert (
                        response.status_code == 200
                        and response.json()["protocol"] == "companion/v1"
                    )
                    assert response.headers["cache-control"] == "no-store"
                    assert client.get("dreams", headers=AUTH).status_code == 404
                    assert client.get("keepsake", headers=AUTH).json()["text"]
                    data = {"id": "1180547e-5964-4077-ad64-e6b91d851efe", "kind": "pet"}
                    for duplicate in (False, True):
                        r = client.post("interaction", headers=AUTH, json=data)
                        assert r.json()["duplicate"] is duplicate
                child.send_signal(signal.SIGINT)
                assert child.wait(timeout=6) == 0
            assert not path.exists()
            log = (directory / tunnel.LOG).read_text()
            assert "local test diagnostic" in log and DEVICE not in log
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()
