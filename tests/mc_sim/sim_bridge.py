"""Real localhost WebSocket bridge, Node subprocess manager, and Zero-External-API guard."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import websockets

from hakimi.security import Rejected

DEFAULT_MC_AGENT_DIR = Path(__file__).resolve().parents[3] / "hakimi-mc-agent"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def resolve_mc_agent_dir(mc_agent_dir: Path | None = None) -> Path:
    """Resolve `hakimi-mc-agent` directory via explicit arg, `MC_AGENT_DIR` env, or sibling repo."""
    if mc_agent_dir is not None:
        return Path(mc_agent_dir)
    env_dir = os.environ.get("MC_AGENT_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_MC_AGENT_DIR


def sim_server_unavailable_reason(mc_agent_dir: Path | None = None) -> str | None:
    """Return human-readable skip reason if Node or Tier-1 `sim_server.mjs` is unavailable."""
    if not shutil.which("node"):
        return "node binary not found in PATH; skipping Tier-2 MC simulation campaign"
    root = resolve_mc_agent_dir(mc_agent_dir)
    script = root / "test" / "sim" / "sim_server.mjs"
    if not script.is_file():
        return (
            f"Tier-1 sim_server.mjs not found at {script} "
            "(set MC_AGENT_DIR or checkout sibling hakimi-mc-agent)"
        )
    if not (root / "node_modules").is_dir():
        return f"hakimi-mc-agent node_modules missing at {root / 'node_modules'}"
    return None


def _is_loopback_url(url: str) -> bool:
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").strip().lower()
    return host in _LOOPBACK_HOSTS


class NoExternalNetworkGuard:
    """Hard runtime guard blocking any non-loopback HTTP egress (guarantees 0 Gemini API calls)."""

    def __init__(self) -> None:
        self._orig_async_send: Any = None
        self._orig_sync_send: Any = None
        self.blocked_urls: list[str] = []

    def __enter__(self) -> NoExternalNetworkGuard:
        orig_async = httpx.AsyncClient.send
        orig_sync = httpx.Client.send
        self._orig_async_send = orig_async
        self._orig_sync_send = orig_sync
        guard = self

        async def _guarded_async_send(
            client: httpx.AsyncClient, request: httpx.Request, *args: Any, **kwargs: Any
        ) -> httpx.Response:
            url = str(request.url)
            if not _is_loopback_url(url):
                guard.blocked_urls.append(url)
                raise AssertionError(f"EXTERNAL_NETWORK_EGRESS_FORBIDDEN: {url}")
            return await orig_async(client, request, *args, **kwargs)

        def _guarded_sync_send(
            client: httpx.Client, request: httpx.Request, *args: Any, **kwargs: Any
        ) -> httpx.Response:
            url = str(request.url)
            if not _is_loopback_url(url):
                guard.blocked_urls.append(url)
                raise AssertionError(f"EXTERNAL_NETWORK_EGRESS_FORBIDDEN: {url}")
            return orig_sync(client, request, *args, **kwargs)

        httpx.AsyncClient.send = _guarded_async_send  # type: ignore[method-assign]
        httpx.Client.send = _guarded_sync_send  # type: ignore[method-assign]
        return self

    def __exit__(self, *_exc: Any) -> None:
        try:
            if self._orig_async_send is not None:
                httpx.AsyncClient.send = self._orig_async_send  # type: ignore[method-assign]
        finally:
            if self._orig_sync_send is not None:
                httpx.Client.send = self._orig_sync_send  # type: ignore[method-assign]
            self._orig_async_send = None
            self._orig_sync_send = None


class SimServerProcess:
    """Manages a single reusable Node.js `test/sim/sim_server.mjs` subprocess."""

    def __init__(
        self,
        *,
        mc_agent_dir: Path | None = None,
        token: str = "sim_mc_bridge_token_deterministic_0123456789",
    ) -> None:
        self.mc_agent_dir = resolve_mc_agent_dir(mc_agent_dir)
        self.token = token
        self.proc: asyncio.subprocess.Process | None = None
        self._sync_proc: subprocess.Popen[bytes] | None = None
        self.bridge_port: int = 0
        self.control_port: int = 0
        self.bridge_ws_url: str = ""
        self.control_url: str = ""

    def start_sync(self) -> None:
        """Start Node sim_server.mjs synchronously (compatible with any loop scope)."""
        node_bin = shutil.which("node")
        if not node_bin:
            raise RuntimeError("node binary not found in PATH")
        script = self.mc_agent_dir / "test" / "sim" / "sim_server.mjs"
        if not script.is_file():
            raise FileNotFoundError(f"Tier-1 sim_server.mjs not found at {script}")

        env = dict(os.environ)
        env["SIM_BRIDGE_TOKEN"] = self.token
        env["SIM_BRIDGE_PORT"] = "0"
        env["SIM_CONTROL_PORT"] = "0"

        self._sync_proc = subprocess.Popen(
            [node_bin, str(script)],
            cwd=str(self.mc_agent_dir),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert self._sync_proc.stdout is not None
        raw_line = self._sync_proc.stdout.readline()
        if not raw_line:
            stderr_text = ""
            if self._sync_proc.stderr is not None:
                stderr_text = self._sync_proc.stderr.read().decode("utf-8", errors="replace")
            self.close_sync()
            raise RuntimeError(f"sim_server.mjs exited early: {stderr_text}")

        info = json.loads(raw_line.decode("utf-8"))
        self.bridge_port = int(info["bridgePort"])
        self.control_port = int(info["controlPort"])
        self.bridge_ws_url = str(info["bridgeWsUrl"])
        self.control_url = str(info["controlUrl"])
        self.token = str(info["token"])

    def close_sync(self) -> None:
        proc = self._sync_proc
        self._sync_proc = None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=2.0)
        if proc.stdout is not None:
            with contextlib.suppress(Exception):
                proc.stdout.close()
        if proc.stderr is not None:
            with contextlib.suppress(Exception):
                proc.stderr.close()

    async def start(self, *, ready_timeout: float = 10.0) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            raise RuntimeError("node binary not found in PATH")
        script = self.mc_agent_dir / "test" / "sim" / "sim_server.mjs"
        if not script.is_file():
            raise FileNotFoundError(f"Tier-1 sim_server.mjs not found at {script}")

        env = dict(os.environ)
        env["SIM_BRIDGE_TOKEN"] = self.token
        env["SIM_BRIDGE_PORT"] = "0"
        env["SIM_CONTROL_PORT"] = "0"

        self.proc = await asyncio.create_subprocess_exec(
            node_bin,
            str(script),
            cwd=str(self.mc_agent_dir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert self.proc.stdout is not None
        try:
            raw_line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=ready_timeout)
        except TimeoutError as exc:
            await self.close()
            raise TimeoutError("Timed out waiting for sim_server.mjs ready line") from exc

        if not raw_line:
            stderr_text = ""
            if self.proc.stderr is not None:
                stderr_text = (await self.proc.stderr.read()).decode("utf-8", errors="replace")
            await self.close()
            raise RuntimeError(f"sim_server.mjs exited early: {stderr_text}")

        info = json.loads(raw_line.decode("utf-8"))
        self.bridge_port = int(info["bridgePort"])
        self.control_port = int(info["controlPort"])
        self.bridge_ws_url = str(info["bridgeWsUrl"])
        self.control_url = str(info["controlUrl"])
        self.token = str(info["token"])

    async def close(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()


class SimWorldController:
    """Out-of-band loopback HTTP client for Tier-1 scenario control & inspection."""

    def __init__(self, control_url: str) -> None:
        if not _is_loopback_url(control_url):
            raise ValueError(f"SimWorldController refuses non-loopback URL: {control_url}")
        self.control_url = control_url
        self._http = httpx.AsyncClient(timeout=10.0)

    async def close(self) -> None:
        await self._http.aclose()

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._http.post(self.control_url, json=payload)
        data = resp.json()
        if not isinstance(data, dict) or not data.get("ok"):
            raise RuntimeError(f"sim_control_failed op={payload.get('op')} resp={data}")
        return data

    async def load_scenario(
        self,
        scenario: dict[str, Any],
        *,
        connect: bool = True,
        runtime_timings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"op": "load_scenario", "scenario": scenario, "connect": connect}
        if runtime_timings:
            body["runtimeTimings"] = dict(runtime_timings)
        return await self._post(body)

    async def inspect_world(self) -> dict[str, Any]:
        return await self._post({"op": "inspect_world"})

    async def step_ticks(self, ticks: int = 1) -> dict[str, Any]:
        return await self._post({"op": "step_ticks", "ticks": int(ticks)})

    async def set_time_of_day(self, time_of_day: int) -> dict[str, Any]:
        return await self._post({"op": "set_time_of_day", "timeOfDay": int(time_of_day)})

    async def advance_time(self, ticks: int) -> dict[str, Any]:
        return await self._post({"op": "advance_time", "ticks": int(ticks)})

    async def spawn_mob(
        self,
        name: str,
        pos: list[float] | tuple[float, float, float],
        *,
        health: int | None = None,
        equipment: list[dict[str, Any]] | None = None,
        custom_name: str | None = None,
        tamed: bool = False,
        owner: str | None = None,
        is_screaming: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "op": "spawn_mob",
            "name": name,
            "pos": list(pos),
            "tamed": tamed,
            "isScreaming": is_screaming,
        }
        if health is not None:
            body["health"] = health
        if equipment is not None:
            body["equipment"] = equipment
        if custom_name is not None:
            body["customName"] = custom_name
        if owner is not None:
            body["owner"] = owner
        return await self._post(body)

    async def spawn_player(
        self, username: str, pos: list[float] | tuple[float, float, float]
    ) -> dict[str, Any]:
        return await self._post({"op": "spawn_player", "username": username, "pos": list(pos)})

    async def move_player(
        self, username: str, pos: list[float] | tuple[float, float, float]
    ) -> dict[str, Any]:
        return await self._post({"op": "move_player", "username": username, "pos": list(pos)})

    async def inject_player_chat(self, username: str, message: str) -> dict[str, Any]:
        return await self._post(
            {"op": "inject_player_chat", "username": username, "message": message}
        )

    async def damage_bot(
        self, amount: float, *, attacker_id: int | None = None, unblockable: bool = False
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "op": "damage_bot",
            "amount": float(amount),
            "unblockable": unblockable,
        }
        if attacker_id is not None:
            body["attackerId"] = attacker_id
        return await self._post(body)

    async def set_vitals(
        self,
        *,
        health: float | None = None,
        food: float | None = None,
        oxygen_level: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"op": "set_vitals"}
        if health is not None:
            body["health"] = health
        if food is not None:
            body["food"] = food
        if oxygen_level is not None:
            body["oxygenLevel"] = oxygen_level
        return await self._post(body)

    async def set_block(
        self,
        x: int,
        y: int,
        z: int,
        name: str,
        *,
        protected_block: bool = False,
        dim: str | None = None,
        properties: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "op": "set_block",
            "x": x,
            "y": y,
            "z": z,
            "name": name,
            "protectedBlock": protected_block,
        }
        if dim is not None:
            body["dim"] = dim
        if properties is not None:
            body["properties"] = properties
        return await self._post(body)

    async def give_item(self, name: str, count: int = 1) -> dict[str, Any]:
        return await self._post({"op": "give_item", "name": name, "count": int(count)})

    async def set_sign(
        self, x: int, y: int, z: int, text: str, *, dim: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"op": "set_sign", "x": x, "y": y, "z": z, "text": text}
        if dim is not None:
            body["dim"] = dim
        return await self._post(body)

    async def teleport_bot(
        self, pos: list[float] | tuple[float, float, float], *, dim: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"op": "teleport_bot", "pos": list(pos)}
        if dim is not None:
            body["dim"] = dim
        return await self._post(body)


class SimNodeTransport:
    """Real localhost WS transport implementing `Service.node_transport` for `sim_server.mjs`."""

    def __init__(self, ws_url: str, token: str) -> None:
        if not _is_loopback_url(ws_url):
            raise ValueError(f"SimNodeTransport refuses non-loopback WS URL: {ws_url}")
        self.ws_url = ws_url
        self.token = token
        self.on_event: Callable[[dict[str, Any]], Awaitable[Any]] | None = None
        self.on_state: Callable[[bool], Awaitable[Any]] | None = None

        self._ws: Any = None
        self._reader_task: asyncio.Task[None] | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._connected: bool = False
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.events: list[dict[str, Any]] = []
        self.rpc_errors: int = 0
        self.inject_timeout_calls: int = 0
        self.inject_ws_flap_on_next_goal: float = 0.0
        self.ws_flaps_triggered: int = 0

    def connected(self) -> bool:
        return self._connected and self._ws is not None

    def status(self) -> dict[str, Any]:
        return {
            "configured": True,
            "online": self.connected(),
            "node_id": "sim-local-cn",
            "region": "CN",
            "capabilities": ["mc.bridge"],
            "rpc_calls": len(self.calls),
            "rpc_errors": self.rpc_errors,
        }

    async def connect(self) -> None:
        self._ws = await websockets.connect(
            self.ws_url,
            additional_headers={"Authorization": f"Bearer {self.token}"},
            max_size=262_144,
        )
        self._connected = True
        self._reader_task = asyncio.create_task(self._read_loop(), name="sim-node-ws-reader")
        if self.on_state is not None:
            await self.on_state(True)

    async def _read_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                frame = json.loads(raw)
                if not isinstance(frame, dict):
                    continue
                ftype = frame.get("type")
                if ftype == "rpc_response":
                    req_id = str(frame.get("id") or "")
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        if frame.get("ok") is True:
                            fut.set_result(dict(frame.get("data") or {}))
                        else:
                            err_code = str(frame.get("error") or "mc_rpc_failed")
                            fut.set_exception(Rejected(err_code))
                elif ftype == "event":
                    ev_name = str(frame.get("event") or "")
                    payload = frame.get("payload") if isinstance(frame.get("payload"), dict) else {}
                    if ev_name in {"mc.snapshot", "mc.milestone"}:
                        relayed = {"event": ev_name, "payload": payload}
                        self.events.append(relayed)
                        if self.on_event is not None:
                            await self.on_event(relayed)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            was_connected = self._connected
            self._connected = False
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(Rejected("mc_bridge_disconnected"))
            self._pending.clear()
            if was_connected and self.on_state is not None:
                with contextlib.suppress(Exception):
                    await self.on_state(False)

    async def call(
        self,
        action: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        if not self.connected():
            self.rpc_errors += 1
            raise Rejected("node_disconnected")
        if action == "mc.dispatch_goal" and self.inject_timeout_calls > 0:
            self.inject_timeout_calls -= 1
            self.rpc_errors += 1
            self.calls.append((action, dict(params or {})))
            raise Rejected("mc_bridge_timeout")
        flap_dur = 0.0
        if action == "mc.dispatch_goal" and self.inject_ws_flap_on_next_goal > 0.0:
            flap_dur = self.inject_ws_flap_on_next_goal
            self.inject_ws_flap_on_next_goal = 0.0
            self.ws_flaps_triggered += 1
        req_id = f"sim-{uuid.uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        self.calls.append((action, dict(params or {})))
        flap_task: asyncio.Task[None] | None = None
        if flap_dur > 0.0:
            flap_task = asyncio.create_task(self.simulate_ws_flap(duration_s=flap_dur))
        try:
            await self._ws.send(
                json.dumps(
                    {
                        "type": "rpc_request",
                        "id": req_id,
                        "action": action,
                        "params": dict(params or {}),
                    },
                    ensure_ascii=False,
                )
            )
            res = await asyncio.wait_for(fut, timeout=timeout or 15.0)
            if flap_task is not None:
                await flap_task
            return res
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            self.rpc_errors += 1
            raise Rejected("mc_rpc_timeout") from exc
        except Rejected:
            self.rpc_errors += 1
            raise
        except Exception as exc:
            self._pending.pop(req_id, None)
            self.rpc_errors += 1
            raise Rejected("mc_bridge_disconnected") from exc
        finally:
            if flap_task is not None and not flap_task.done():
                with contextlib.suppress(Exception):
                    await flap_task

    async def simulate_ws_flap(self, *, duration_s: float = 0.08) -> None:
        """Simulate a brief CN node WS disconnect flap within the grace window."""
        if self.on_state is not None:
            await self.on_state(False)
        await asyncio.sleep(duration_s)
        if self.on_state is not None:
            await self.on_state(True)

    async def close(self) -> None:
        self._connected = False
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
            self._ws = None
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
            self._reader_task = None
