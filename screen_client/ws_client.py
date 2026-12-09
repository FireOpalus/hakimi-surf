"""Authenticated WebSocket client for hakimi-surf /ws/screen protocol."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any

from .config import ScreenClientConfig, is_lan_or_private_ws_url, sanitize_screen_text

log = logging.getLogger("screen_client.ws")

FrameCallback = Callable[[dict[str, Any]], Any]
DisconnectCallback = Callable[[], Any]


class ScreenWsError(RuntimeError):
    """Raised on /ws/screen connection, handshake, or protocol failure."""


class ScreenWsClient:
    """Async client speaking /ws/screen with LAN proxy-bypass and fallback URL support."""

    def __init__(
        self,
        config: ScreenClientConfig,
        *,
        connect_factory: Callable[..., Any] | None = None,
        on_commentary_ready: FrameCallback | None = None,
        on_commentary_result: FrameCallback | None = None,
        on_config_sync: FrameCallback | None = None,
        on_error: FrameCallback | None = None,
        on_disconnect: DisconnectCallback | None = None,
    ) -> None:
        self._config = config
        self._connect_factory = connect_factory
        self._on_commentary_ready = on_commentary_ready
        self._on_commentary_result = on_commentary_result
        self._on_config_sync = on_config_sync
        self._on_error = on_error
        self._on_disconnect = on_disconnect

        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        self._closing = False

        self._ready_waiter: asyncio.Future[dict[str, Any]] | None = None
        self._ack_waiters: deque[asyncio.Future[dict[str, Any]]] = deque()
        self._pause_waiter: asyncio.Future[dict[str, Any]] | None = None
        self._resume_waiter: asyncio.Future[dict[str, Any]] | None = None
        self._stop_waiter: asyncio.Future[dict[str, Any]] | None = None
        self._pong_waiters: deque[tuple[float, asyncio.Future[float]]] = deque()

        self.active_url: str = ""
        self.server_config: dict[str, Any] = {}
        self.paused: bool = False

    @property
    def connected(self) -> bool:
        return (
            self._ws is not None
            and not self._closing
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    def _build_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._config.ws_token}",
            "X-Screen-Adapter": self._config.adapter_id,
            "X-Screen-Client-Id": self._config.client_id,
        }

    async def _open_ws(self, url: str, headers: dict[str, str]) -> Any:
        if self._connect_factory is not None:
            return await self._connect_factory(url, additional_headers=headers)

        from websockets.asyncio.client import connect as ws_connect

        from voice_client.companion_ws import _resolve_ws_proxy

        kwargs: dict[str, Any] = {
            "additional_headers": headers,
            "max_size": 8 * 1024 * 1024,
            "open_timeout": 10.0,
            "ping_interval": None,
            "proxy": None if is_lan_or_private_ws_url(url) else _resolve_ws_proxy(url),
        }
        try:
            return await ws_connect(url, **kwargs)
        except TypeError:
            kwargs.pop("proxy", None)
            return await ws_connect(url, **kwargs)

    async def connect(self) -> str:
        """Open WebSocket connection (trying primary URL first, then optional fallback)."""
        if self.connected:
            return self.active_url
        urls = self._config.candidate_urls()
        if not urls:
            raise ScreenWsError("未配置 SCREEN_WS_URL。")

        self._closing = False
        headers = self._build_headers()
        last_exc: Exception | None = None
        ws: Any = None
        chosen = ""
        for url in urls:
            try:
                ws = await self._open_ws(url, headers)
                chosen = url
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_exc = exc
                log.warning(
                    "Screen WS connect failed for %s: %s",
                    sanitize_screen_text(url, self._config),
                    sanitize_screen_text(str(exc), self._config),
                )
        if ws is None:
            detail = sanitize_screen_text(str(last_exc or "connection_failed"), self._config)
            raise ScreenWsError(f"无法连接 /ws/screen: {detail}")

        self._ws = ws
        self.active_url = chosen
        self._reader_task = asyncio.create_task(self._reader_loop(), name="screen-ws-reader")
        self._keepalive_task = asyncio.create_task(
            self._keepalive_loop(), name="screen-ws-keepalive"
        )
        return chosen

    async def start_watch(
        self,
        *,
        game_title: str = "",
        window_title: str = "",
        timeout: float = 10.0,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Send watch.start and wait for watch.ready."""
        if not self.connected:
            raise ScreenWsError("Screen WebSocket 未连接")
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._ready_waiter = fut
        try:
            await self._send_frame(
                {
                    "type": "watch.start",
                    "game_title": game_title,
                    "window_title": window_title,
                }
            )
            async with asyncio.timeout(timeout):
                return await fut
        finally:
            if self._ready_waiter is fut:
                self._ready_waiter = None

    async def push_frames(
        self,
        frames_b64: Sequence[str],
        *,
        request_commentary: bool = False,
        change_score: float = 0.0,
        captured_at: float | None = None,
        game_title: str | None = None,
        window_title: str | None = None,
        turn_id: str | None = None,
        timeout: float = 10.0,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Send frame.push (1-2 base64 JPEGs) and await frame.ack."""
        if not self.connected:
            raise ScreenWsError("Screen WebSocket 未连接")
        if not frames_b64:
            return {"type": "frame.ack", "accepted": 0, "buffered": 0}
        tid = turn_id or f"sw-{uuid.uuid4().hex[:12]}"
        payload: dict[str, Any] = {
            "type": "frame.push",
            "turn_id": tid,
            "frames": list(frames_b64[:2]),
            "change_score": round(max(0.0, min(1.0, float(change_score))), 4),
            "captured_at": round(time.time() if captured_at is None else float(captured_at), 3),
            "request_commentary": bool(request_commentary),
        }
        if game_title is not None:
            payload["game_title"] = game_title
        if window_title is not None:
            payload["window_title"] = window_title

        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._ack_waiters.append(fut)
        try:
            await self._send_frame(payload)
            async with asyncio.timeout(timeout):
                return await fut
        finally:
            with contextlib.suppress(ValueError):
                self._ack_waiters.remove(fut)

    async def pause_watch(self, timeout: float = 5.0) -> dict[str, Any]:  # noqa: ASYNC109
        """Send watch.pause (wipes server RAM frames immediately) and await watch.paused."""
        if not self.connected:
            return {}
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pause_waiter = fut
        try:
            await self._send_frame({"type": "watch.pause"})
            async with asyncio.timeout(timeout):
                res = await fut
            self.paused = True
            return res
        finally:
            if self._pause_waiter is fut:
                self._pause_waiter = None

    async def resume_watch(self, timeout: float = 5.0) -> dict[str, Any]:  # noqa: ASYNC109
        """Send watch.resume and await watch.resumed."""
        if not self.connected:
            return {}
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._resume_waiter = fut
        try:
            await self._send_frame({"type": "watch.resume"})
            async with asyncio.timeout(timeout):
                res = await fut
            self.paused = False
            return res
        finally:
            if self._resume_waiter is fut:
                self._resume_waiter = None

    async def stop_watch(self, timeout: float = 5.0) -> dict[str, Any]:  # noqa: ASYNC109
        """Send watch.stop and await watch.stopped."""
        if not self.connected:
            return {}
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._stop_waiter = fut
        try:
            await self._send_frame({"type": "watch.stop"})
            async with asyncio.timeout(timeout):
                return await fut
        finally:
            if self._stop_waiter is fut:
                self._stop_waiter = None

    async def ping(self, timeout: float = 10.0) -> float:  # noqa: ASYNC109
        """Send application-level ping and return RTT in milliseconds."""
        if not self.connected:
            raise ScreenWsError("Screen WebSocket 未连接")
        fut: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        entry = (time.monotonic(), fut)
        self._pong_waiters.append(entry)
        try:
            await self._send_frame({"type": "ping"})
            async with asyncio.timeout(timeout):
                return await fut
        finally:
            with contextlib.suppress(ValueError):
                self._pong_waiters.remove(entry)

    async def close(self) -> None:
        """Stop background loops and close the WebSocket cleanly."""
        self._closing = True
        tasks = [
            t for t in (self._keepalive_task, self._reader_task) if t is not None and not t.done()
        ]
        self._keepalive_task = None
        self._reader_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        ws = self._ws
        self._ws = None
        if ws is not None:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(2.0):
                    await ws.close()
        self._fail_waiters(ScreenWsError("Screen WebSocket 已关闭"))

    async def _send_frame(self, frame: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise ScreenWsError("Screen WebSocket 未连接")
        raw = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
        async with self._send_lock:
            ws = self._ws
            if ws is None:
                raise ScreenWsError("Screen WebSocket 未连接")
            try:
                await ws.send(raw)
            except Exception as exc:
                raise ScreenWsError(
                    f"发送帧失败: {sanitize_screen_text(str(exc), self._config)}"
                ) from None

    async def _invoke(self, cb: Callable[..., Any] | None, *args: Any) -> None:
        if cb is None:
            return
        try:
            res = cb(*args)
            if inspect.isawaitable(res):
                await res
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "Screen WS callback error: %s", sanitize_screen_text(str(exc), self._config)
            )

    def _fail_waiters(self, exc: BaseException) -> None:
        for waiter in (
            self._ready_waiter,
            self._pause_waiter,
            self._resume_waiter,
            self._stop_waiter,
        ):
            if waiter is not None and not waiter.done():
                waiter.set_exception(exc)
        while self._ack_waiters:
            fut = self._ack_waiters.popleft()
            if not fut.done():
                fut.set_exception(exc)
        while self._pong_waiters:
            _, fut = self._pong_waiters.popleft()
            if not fut.done():
                fut.set_exception(exc)

    async def _keepalive_loop(self) -> None:
        interval = max(1.0, float(self._config.ping_interval_sec))
        try:
            while not self._closing and self._ws is not None:
                await asyncio.sleep(interval)
                if self._closing or not self.connected:
                    break
                with contextlib.suppress(Exception):
                    await self.ping(timeout=min(10.0, interval))
        except asyncio.CancelledError:
            raise

    async def _reader_loop(self) -> None:
        try:
            while not self._closing and self._ws is not None:
                raw = await self._ws.recv()
                if not isinstance(raw, str):
                    continue
                frame = json.loads(raw)
                if not isinstance(frame, dict):
                    continue
                await self._dispatch(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closing:
                detail = sanitize_screen_text(str(exc), self._config)
                self._fail_waiters(ScreenWsError(f"连接断开: {detail}"))
                await self._invoke(self._on_disconnect)
        finally:
            if not self._closing:
                self._fail_waiters(ScreenWsError("Screen WebSocket reader ended"))

    async def _dispatch(self, frame: dict[str, Any]) -> None:
        typ = str(frame.get("type") or "").strip()
        if typ == "watch.ready":
            cfg = frame.get("config")
            if isinstance(cfg, dict):
                self.server_config = cfg
            self.paused = bool(frame.get("paused", False))
            if self._ready_waiter is not None and not self._ready_waiter.done():
                self._ready_waiter.set_result(frame)
        elif typ == "frame.ack":
            if self._ack_waiters:
                fut = self._ack_waiters.popleft()
                if not fut.done():
                    fut.set_result(frame)
        elif typ == "watch.paused":
            self.paused = True
            if self._pause_waiter is not None and not self._pause_waiter.done():
                self._pause_waiter.set_result(frame)
        elif typ == "watch.resumed":
            self.paused = False
            if self._resume_waiter is not None and not self._resume_waiter.done():
                self._resume_waiter.set_result(frame)
        elif typ == "watch.stopped":
            self.paused = False
            if self._stop_waiter is not None and not self._stop_waiter.done():
                self._stop_waiter.set_result(frame)
        elif typ == "pong":
            if self._pong_waiters:
                sent_at, fut = self._pong_waiters.popleft()
                if not fut.done():
                    fut.set_result(max(0.0, (time.monotonic() - sent_at) * 1000.0))
        elif typ == "config.sync":
            cfg = frame.get("config")
            if isinstance(cfg, dict):
                self.server_config = cfg
            await self._invoke(self._on_config_sync, frame)
        elif typ == "commentary.ready":
            await self._invoke(self._on_commentary_ready, frame)
        elif typ == "commentary.result":
            await self._invoke(self._on_commentary_result, frame)
        elif typ == "error":
            reason = sanitize_screen_text(str(frame.get("reason") or "screen_error"), self._config)
            if self._ready_waiter is not None and not self._ready_waiter.done():
                self._ready_waiter.set_exception(ScreenWsError(reason))
            await self._invoke(self._on_error, frame)
