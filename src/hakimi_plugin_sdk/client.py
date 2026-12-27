"""Standalone reverse WebSocket runtime client for Hakimi remote plugins."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from websockets.asyncio.client import connect as ws_connect

from .blob_store import PluginBlobStore, _InboundBlobTransfer, _OutboundBlobEntry
from .kernel_api import _KernelApiMixin
from .models import (
    _ACTION_NAME_RE,
    _CODE_RE,
    _CONTROL_NOTIF_KINDS,
    _DEFAULT_MAX_FRAME_BYTES,
    _MAX_NOTIF_QUEUE_SIZE,
    _PLUGIN_ID_RE,
    _UNSET,
    _VALID_WINDOWS,
    ActionSpec,
    OutputCapKey,
    PluginRpcError,
    PluginRuntimeConfig,
    ThinkingLevel,
    ThinkingSceneSpec,
    _as_result_dict,
    _BoundedNotifQueue,
    _extract_close_code,
    _invoke_callback,
    _no_duplicate_keys,
    _reject_constant,
    compute_backoff_step,
    decode_ws_json_frame,
)
from .protocol import (
    BLOB_HARD_MAX_BYTES,
    BLOB_RPC_GET,
    BLOB_RPC_PUT,
    BLOB_RPC_RELEASE,
    BlobResult,
)

log = logging.getLogger("hakimi_plugin_sdk")

_ACK_FRAME_TYPES = frozenset(
    {
        "plugin.welcome",
        "plugin.ready",
        "plugin.status.ack",
        "world.event.ack",
        "world.activity.ack",
        "world.reaction.ack",
        "owner.notify.ack",
    }
)


class HakimiPluginClient(_KernelApiMixin):
    """Persistent reverse-WebSocket client for an out-of-process Hakimi plugin."""

    def __init__(
        self,
        config: PluginRuntimeConfig,
        *,
        actions: Sequence[ActionSpec] = (),
        thinking_scenes: Sequence[ThinkingSceneSpec] = (),
        chat_platforms: Sequence[str] = (),
        initial_status: dict[str, Any] | None = None,
        configuration_issue: str | None = None,
        connect_factory: Callable[..., Any] | None = None,
        max_frame_bytes: int = _DEFAULT_MAX_FRAME_BYTES,
        max_blob_bytes: int = BLOB_HARD_MAX_BYTES,
        handshake_timeout: float = 15.0,
        idle_timeout: float | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.config = config
        self._connect_factory = connect_factory
        self._blobs = PluginBlobStore(
            max_frame_bytes=max(16_384, int(max_frame_bytes)),
            max_blob_bytes=min(max(0, int(max_blob_bytes)), BLOB_HARD_MAX_BYTES),
        )
        self.handshake_timeout = max(0.05, float(handshake_timeout))
        self.idle_timeout = (
            float(idle_timeout)
            if idle_timeout is not None
            else max(float(config.heartbeat_seconds) * 3.0, 60.0)
        )
        self._rng = rng

        self._actions: dict[str, ActionSpec] = {}
        for spec in actions:
            self.register_action(spec)
        self._thinking_scenes: dict[str, ThinkingSceneSpec] = {}
        for scene in thinking_scenes:
            self.register_thinking_scene(scene)
        self._chat_platforms: list[str] = list(
            dict.fromkeys([*config.chat_platforms, *chat_platforms])
        )
        self._last_status: dict[str, Any] = dict(initial_status or {})
        self._configuration_issue: str | None = configuration_issue
        self._unavailable_actions: dict[str, str | None] = {}

        self._sensor_handler: Callable[..., Any] | None = None
        self._rpc_handlers: dict[str, Callable[..., Any]] = {}
        self._on_connect_handlers: list[Callable[..., Any]] = []
        self._on_world_event_handlers: list[Callable[..., Any]] = []
        self._on_switch_handlers: list[Callable[..., Any]] = []
        self._on_node_event_handlers: list[Callable[..., Any]] = []
        self._on_node_state_handlers: list[Callable[..., Any]] = []

        self._ws: Any = None
        self._connecting_ws: Any = None
        self._connected: bool = False
        self.module_enabled: bool = True
        self.module_disable_seq: int = 0
        self._connected_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._runner_task: asyncio.Task[None] | None = None
        self._rpc_tasks: set[asyncio.Task[None]] = set()
        self._pending_kernel_rpcs: dict[str, asyncio.Future[Any]] = {}
        self._pending_chat_acks: dict[str, asyncio.Future[str]] = {}
        self._inbound_blobs: dict[str, _InboundBlobTransfer] = self._blobs.inbound
        self._outbound_blobs: dict[str, _OutboundBlobEntry] = self._blobs.outbound
        self.welcome_payload: dict[str, Any] | None = None
        self.backoff_history: list[float] = []

    @property
    def max_frame_bytes(self) -> int:
        return self._blobs.max_frame_bytes

    @max_frame_bytes.setter
    def max_frame_bytes(self, value: int) -> None:
        self._blobs.max_frame_bytes = int(value)

    @property
    def max_blob_bytes(self) -> int:
        return self._blobs.max_blob_bytes

    @max_blob_bytes.setter
    def max_blob_bytes(self, value: int) -> None:
        self._blobs.max_blob_bytes = int(value)

    @property
    def connected(self) -> bool:
        return self._connected and self._ws is not None

    @property
    def actions(self) -> dict[str, ActionSpec]:
        return dict(self._actions)

    @property
    def thinking_scenes(self) -> dict[str, ThinkingSceneSpec]:
        return dict(self._thinking_scenes)

    def register_action(self, spec: ActionSpec) -> ActionSpec:
        self._actions[spec.name] = spec
        return spec

    def action(
        self,
        name: str,
        description: str,
        *,
        arguments: dict[str, Any] | None = None,
        origins: Sequence[str] = ("planner",),
        effortful: bool = False,
        interrupts_focus: bool = False,
        window: str = "any",
        social: bool = False,
        owner_only: bool = False,
        aliases: Sequence[Sequence[Any]] = (),
        budget_lane: Literal["patrol", "proactive"] | None = None,
        quotas: Sequence[dict[str, str]] | None = None,
        timeout_seconds: float | None = None,
    ) -> Callable[
        [Callable[[dict[str, Any]], Awaitable[dict[str, Any] | BlobResult]]], Callable[..., Any]
    ]:
        """Decorator registering an ActionSpec handler."""

        def _decorator(
            fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | BlobResult]],
        ) -> Any:
            self.register_action(
                ActionSpec(
                    name=name,
                    description=description,
                    arguments=dict(arguments or {}),
                    origins=list(origins),
                    effortful=effortful,
                    interrupts_focus=interrupts_focus,
                    window=window,
                    social=social,
                    owner_only=owner_only,
                    aliases=[list(item) for item in aliases],
                    budget_lane=budget_lane,
                    quotas=[dict(item) for item in quotas] if quotas is not None else None,
                    timeout_seconds=timeout_seconds,
                    handler=fn,
                )
            )
            return fn

        return _decorator

    def register_thinking_scene(self, spec: ThinkingSceneSpec) -> ThinkingSceneSpec:
        self._thinking_scenes[spec.key] = spec
        return spec

    def sensor(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering the ``sensor.read`` handler."""

        def _decorator(target: Callable[..., Any]) -> Callable[..., Any]:
            self._sensor_handler = target
            return target

        return _decorator(fn) if fn is not None else _decorator

    def rpc(self, method: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator registering a custom ``rpc.call`` method handler."""

        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.register_rpc(method, fn)
            return fn

        return _decorator

    def register_rpc(self, method: str, handler: Callable[..., Any]) -> None:
        if not method or not isinstance(method, str):
            raise ValueError("rpc method must be a non-empty string")
        self._rpc_handlers[method] = handler

    def _register_rpc_decorator(self, method: str, fn: Callable[..., Any] | None) -> Any:
        def _decorator(target: Callable[..., Any]) -> Callable[..., Any]:
            self.register_rpc(method, target)
            return target

        return _decorator(fn) if fn is not None else _decorator

    def _register_list_decorator(
        self, target_list: list[Callable[..., Any]], fn: Callable[..., Any] | None
    ) -> Any:
        def _decorator(target: Callable[..., Any]) -> Callable[..., Any]:
            target_list.append(target)
            return target

        return _decorator(fn) if fn is not None else _decorator

    def on_connect(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering a callback executed after ``plugin.welcome``."""
        return self._register_list_decorator(self._on_connect_handlers, fn)

    def on_world_event(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering a handler for ``world.event.broadcast``."""
        return self._register_list_decorator(self._on_world_event_handlers, fn)

    def on_chat_delivery(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering the ``delivery.send`` RPC handler."""
        return self._register_rpc_decorator("delivery.send", fn)

    def on_voice_delivery(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering the ``delivery.send_voice`` RPC handler."""
        return self._register_rpc_decorator("delivery.send_voice", fn)

    def on_media_delivery(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering the ``delivery.send_media`` RPC handler."""
        return self._register_rpc_decorator("delivery.send_media", fn)

    def on_document_delivery(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering the ``delivery.send_document`` RPC handler."""
        return self._register_rpc_decorator("delivery.send_document", fn)

    def on_react_delivery(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering the ``delivery.react`` RPC handler."""
        return self._register_rpc_decorator("delivery.react", fn)

    def on_typing_delivery(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering the ``delivery.typing`` RPC handler."""
        return self._register_rpc_decorator("delivery.typing", fn)

    def on_media_fetch(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering the ``media.fetch`` RPC handler (returns ``BlobResult``)."""
        return self._register_rpc_decorator("media.fetch", fn)

    def on_config_update(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering the ``config.update`` RPC handler."""
        return self._register_rpc_decorator("config.update", fn)

    def on_switch(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering a handler for ``module.switch`` (``enabled: bool``)."""
        return self._register_list_decorator(self._on_switch_handlers, fn)

    def on_node_event(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering a handler for ``node.event`` (``frame: dict[str, Any]``)."""
        return self._register_list_decorator(self._on_node_event_handlers, fn)

    def on_node_state(self, fn: Callable[..., Any] | None = None) -> Any:
        """Decorator registering a handler for ``node.state`` (``connected: bool``)."""
        return self._register_list_decorator(self._on_node_state_handlers, fn)

    def set_status_cache(
        self,
        status: dict[str, Any],
        *,
        configuration_issue: str | None = None,
        unavailable_actions: dict[str, str | None] | None = None,
    ) -> None:
        """Update cached initial status and configuration issue sent on next handshake."""
        self._last_status = dict(status)
        self._configuration_issue = configuration_issue
        if unavailable_actions is not None:
            self._unavailable_actions = dict(unavailable_actions)

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.token}",
            "X-Plugin-Id": self.config.plugin_id,
        }

    def hello_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "plugin.hello",
            "protocol_version": 1,
            "display_name": self.config.display_name,
            "description": self.config.description,
            "scopes": list(self.config.scopes),
            "actions": [spec.to_hello_dict() for spec in self._actions.values()],
            "thinking_scenes": [spec.to_hello_dict() for spec in self._thinking_scenes.values()],
            "chat_platforms": list(self._chat_platforms),
            "capabilities": list(self.config.capabilities),
            "admin_panel": self.config.admin_panel,
            "attention_level": self.config.attention_level,
            "configuration_issue": self._configuration_issue,
            "initial_status": dict(self._last_status),
            "event_subscriptions": list(self.config.event_subscriptions),
        }
        if self.config.session_exit_action is not None:
            payload["session_exit_action"] = self.config.session_exit_action
        if self.config.voice_format is not None:
            payload["voice_format"] = self.config.voice_format
        return payload

    async def _ws_send(self, ws: Any, frame: dict[str, Any]) -> None:
        raw = json.dumps(frame, ensure_ascii=False, allow_nan=False)
        if len(raw.encode("utf-8")) > self.max_frame_bytes:
            raise PluginRpcError("plugin_frame_too_large")
        async with self._send_lock:
            if hasattr(ws, "send"):
                await ws.send(raw)
            elif hasattr(ws, "send_text"):
                await ws.send_text(raw)
            else:
                raise AttributeError("WebSocket object must implement send() or send_text()")

    async def _ws_recv(self, ws: Any) -> str | bytes:
        if hasattr(ws, "recv"):
            return await ws.recv()
        if hasattr(ws, "receive"):
            return await ws.receive()
        if hasattr(ws, "receive_text"):
            return await ws.receive_text()
        raise AttributeError("WebSocket object must implement recv() or receive()")

    async def _ws_close(self, ws: Any, code: int = 1000) -> None:
        close_fn = getattr(ws, "close", None)
        if close_fn is None:
            return
        with contextlib.suppress(Exception):
            sig = inspect.signature(close_fn)
            if "code" in sig.parameters or len(sig.parameters) >= 1:
                res = close_fn(code)
            else:
                res = close_fn()
            if inspect.isawaitable(res):
                await res

    async def _send_live_frame(self, frame: dict[str, Any]) -> None:
        ws = self._ws
        if not self._connected or ws is None:
            raise PluginRpcError("plugin_disconnected", "not connected")
        try:
            await self._ws_send(ws, frame)
        except PluginRpcError:
            raise
        except Exception:
            raise PluginRpcError("plugin_disconnected", "send failed") from None

    async def _kernel_request(
        self,
        frame: dict[str, Any],
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> Any:
        ws = self._ws
        if not self._connected or ws is None:
            raise PluginRpcError("plugin_disconnected", "not connected")

        req_id = uuid.uuid4().hex
        outbound = dict(frame)
        outbound["id"] = req_id
        effective_timeout = float(self.config.rpc_timeout if timeout is None else timeout)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        # Chat admission uses its own reply type, independent of kernel.result / ai.result.
        pending = (
            self._pending_chat_acks
            if frame.get("type") == "chat.inbound"
            else self._pending_kernel_rpcs
        )
        pending[req_id] = future
        try:
            async with asyncio.timeout(effective_timeout):
                await self._send_live_frame(outbound)
                return await future
        except TimeoutError:
            raise PluginRpcError(
                "plugin_rpc_timeout", f"timed out waiting for {frame.get('type')}"
            ) from None
        finally:
            pending.pop(req_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    def _fail_pending_kernel_rpcs(self, code: str = "plugin_disconnected") -> None:
        for pending in (self._pending_kernel_rpcs, self._pending_chat_acks):
            for future in list(pending.values()):
                if not future.done():
                    future.set_exception(PluginRpcError(code))
            pending.clear()

    def _resolve_pending_rpc(
        self,
        frame: dict[str, Any],
        *,
        default_error: str,
        result_extractor: Callable[[dict[str, Any]], Any],
    ) -> None:
        req_id = frame.get("id")
        fut = self._pending_kernel_rpcs.get(req_id) if isinstance(req_id, str) else None
        if fut is None or fut.done():
            return
        if frame.get("ok", False):
            fut.set_result(result_extractor(frame))
        else:
            fut.set_exception(
                PluginRpcError(
                    str(frame.get("error") or default_error),
                    str(frame.get("message") or ""),
                )
            )

    def _clear_blobs(self) -> None:
        self._blobs.clear()

    def _evict_expired_blobs(self, now: float | None = None) -> None:
        self._blobs.evict_expired(now)

    def _total_buffered_blob_bytes(self) -> int:
        return self._blobs.total_buffered_bytes()

    def _blob_buffer_limit(self) -> int:
        return self._blobs.buffer_limit()

    def _handle_blob_put(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._blobs.handle_put(params)

    def _handle_blob_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._blobs.handle_get(params)

    def _handle_blob_release(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._blobs.handle_release(params)

    def _resolve_inbound_blob(self, params: dict[str, Any]) -> None:
        self._blobs.resolve_inbound(params)

    def _package_outbound_result(self, req_id: str, result: Any) -> tuple[Any, str | None]:
        return self._blobs.package_outbound(req_id, result)

    async def _send_rpc_result(
        self,
        ws: Any,
        req_id: str,
        *,
        ok: bool,
        result: Any = None,
        error: str | None = None,
    ) -> bool:
        frame: dict[str, Any]
        if ok:
            frame = {"type": "rpc.result", "id": req_id, "ok": True, "result": result}
        else:
            code = str(error or "plugin_rpc_failed")
            if not _CODE_RE.fullmatch(code):
                code = "plugin_rpc_failed"
            frame = {"type": "rpc.result", "id": req_id, "ok": False, "error": code}
        try:
            await self._ws_send(ws, frame)
            return True
        except PluginRpcError as exc:
            if exc.code == "plugin_frame_too_large" and ok:
                with contextlib.suppress(Exception):
                    await self._ws_send(
                        ws,
                        {
                            "type": "rpc.result",
                            "id": req_id,
                            "ok": False,
                            "error": "plugin_frame_too_large",
                        },
                    )
            return False
        except Exception:
            return False

    async def _dispatch_rpc_handler(
        self,
        ws: Any,
        req_id: str,
        handler: Callable[..., Any],
        params: dict[str, Any],
    ) -> str | None:
        self._resolve_inbound_blob(params)
        result = await _invoke_callback(handler, params)
        packed, outbound_blob_id = self._package_outbound_result(req_id, result)
        sent = await self._send_rpc_result(ws, req_id, ok=True, result=packed)
        if not sent and outbound_blob_id is not None:
            self._outbound_blobs.pop(outbound_blob_id, None)
        return outbound_blob_id

    async def _handle_rpc_call(self, ws: Any, frame: dict[str, Any]) -> None:
        req_id = frame.get("id")
        method = frame.get("method")
        raw_params = frame.get("params")
        if not isinstance(req_id, str) or not req_id:
            return
        if not isinstance(method, str) or not method:
            await self._send_rpc_result(ws, req_id, ok=False, error="plugin_invalid_schema")
            return
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = dict(raw_params)
        else:
            await self._send_rpc_result(ws, req_id, ok=False, error="plugin_invalid_schema")
            return

        outbound_blob_id: str | None = None
        try:
            blob_handlers = {
                BLOB_RPC_PUT: self._handle_blob_put,
                BLOB_RPC_GET: self._handle_blob_get,
                BLOB_RPC_RELEASE: self._handle_blob_release,
            }
            if method in blob_handlers:
                res = blob_handlers[method](params)
                await self._send_rpc_result(ws, req_id, ok=True, result=res)
                return

            if method == "action.run":
                action_name = params.get("action")
                if not isinstance(action_name, str) or action_name not in self._actions:
                    await self._send_rpc_result(ws, req_id, ok=False, error="action_not_found")
                    return
                if not isinstance(params.get("arguments"), dict):
                    params["arguments"] = {}
                outbound_blob_id = await self._dispatch_rpc_handler(
                    ws, req_id, self._actions[action_name].handler, params
                )
                return

            if method == "sensor.read":
                if self._sensor_handler is None:
                    await self._send_rpc_result(ws, req_id, ok=False, error="sensor_not_configured")
                    return
                raw_sensor = await _invoke_callback(self._sensor_handler, params)
                if isinstance(raw_sensor, dict):
                    sensor_res = raw_sensor
                elif raw_sensor is None:
                    sensor_res = {"summary": ""}
                else:
                    sensor_res = {"summary": str(raw_sensor)}
                await self._send_rpc_result(ws, req_id, ok=True, result=sensor_res)
                return

            handler = self._rpc_handlers.get(method)
            if handler is None:
                await self._send_rpc_result(ws, req_id, ok=False, error="rpc_method_not_found")
                return
            outbound_blob_id = await self._dispatch_rpc_handler(ws, req_id, handler, params)
        except asyncio.CancelledError:
            if outbound_blob_id is not None:
                self._outbound_blobs.pop(outbound_blob_id, None)
            raise
        except PluginRpcError as exc:
            if outbound_blob_id is not None:
                self._outbound_blobs.pop(outbound_blob_id, None)
            await self._send_rpc_result(ws, req_id, ok=False, error=exc.code)
        except Exception as exc:
            if outbound_blob_id is not None:
                self._outbound_blobs.pop(outbound_blob_id, None)
            log.warning(
                "event=plugin_rpc_handler_error plugin=%s method=%s err=%s",
                self.config.plugin_id,
                method,
                type(exc).__name__,
            )
            await self._send_rpc_result(ws, req_id, ok=False, error="plugin_internal_error")

    async def _run_notifications(self, queue: Any) -> None:
        handler_map = {
            "on_connect": self._on_connect_handlers,
            "world_event": self._on_world_event_handlers,
            "switch": self._on_switch_handlers,
            "node_event": self._on_node_event_handlers,
            "node_state": self._on_node_state_handlers,
        }
        while True:
            kind, payload = await queue.get()
            try:
                for cb in handler_map.get(kind, ()):
                    await _invoke_callback(cb, payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "event=plugin_notification_error plugin=%s kind=%s err=%s",
                    self.config.plugin_id,
                    kind,
                    type(exc).__name__,
                )

    async def _send_pong(self, ws: Any, frame: dict[str, Any]) -> None:
        pong: dict[str, Any] = {"type": "pong", "ts": frame.get("ts")}
        if isinstance(frame.get("id"), str):
            pong["id"] = frame["id"]
        await self._ws_send(ws, pong)

    async def _perform_handshake(self, ws: Any) -> dict[str, Any]:
        await self._ws_send(ws, self.hello_payload())
        async with asyncio.timeout(self.handshake_timeout):
            while True:
                raw = await self._ws_recv(ws)
                frame = decode_ws_json_frame(raw, self.max_frame_bytes)
                ftype = frame.get("type")
                if ftype == "ping":
                    await self._send_pong(ws, frame)
                    continue
                if ftype == "error":
                    raise PluginRpcError(str(frame.get("reason") or "plugin_handshake_rejected"))
                if ftype in {"plugin.welcome", "plugin.ready"}:
                    return frame
                raise PluginRpcError("plugin_invalid_handshake")

    def _observe_module_switch(self, frame: dict[str, Any]) -> None:
        # An on_connect handler can still be awaiting a slow network call.
        # A quick off/on pair must invalidate older work before callbacks drain.
        self.module_enabled = bool(frame.get("enabled", True))
        if not self.module_enabled:
            self.module_disable_seq += 1

    async def _dispatch_session_frame(
        self, ws: Any, frame: dict[str, Any], notif_queue: Any
    ) -> None:
        ftype = frame.get("type")
        if ftype == "ping":
            await self._send_pong(ws, frame)
            return
        if ftype == "pong" or ftype in _ACK_FRAME_TYPES:
            return
        if ftype == "chat.inbound.ack":
            req_id = frame.get("id")
            future = self._pending_chat_acks.get(req_id) if isinstance(req_id, str) else None
            if future is not None and not future.done():
                status = frame.get("status")
                if isinstance(status, str) and status:
                    future.set_result(status)
                else:
                    future.set_exception(PluginRpcError("plugin_invalid_chat_ack"))
            return
        if ftype in {"rpc.call", "rpc.request"}:
            task = asyncio.create_task(self._handle_rpc_call(ws, frame))
            self._rpc_tasks.add(task)
            task.add_done_callback(self._rpc_tasks.discard)
            return
        if ftype == "kernel.result":
            self._resolve_pending_rpc(
                frame,
                default_error="kernel_rpc_failed",
                result_extractor=lambda item: item.get("result"),
            )
            return
        if ftype == "ai.result":
            self._resolve_pending_rpc(
                frame,
                default_error="ai_generate_failed",
                result_extractor=lambda item: {"text": str(item.get("text") or "")},
            )
            return
        if ftype == "world.event.broadcast":
            raw_ev = frame.get("event")
            ev = (
                raw_ev
                if isinstance(raw_ev, dict)
                else {k: v for k, v in frame.items() if k != "type"}
            )
            notif_queue.put_nowait(("world_event", ev))
            return
        if ftype == "module.switch":
            self._observe_module_switch(frame)
            notif_queue.put_nowait(("switch", self.module_enabled))
            return
        if ftype == "node.event":
            raw_inner = frame.get("frame")
            inner = (
                raw_inner
                if isinstance(raw_inner, dict)
                else {k: v for k, v in frame.items() if k != "type"}
            )
            notif_queue.put_nowait(("node_event", inner))
            return
        if ftype == "node.state":
            notif_queue.put_nowait(("node_state", bool(frame.get("connected", False))))
            return
        if ftype == "error":
            log.warning(
                "event=plugin_server_error plugin=%s reason=%s",
                self.config.plugin_id,
                frame.get("reason"),
            )

    async def _serve_session(self, ws: Any) -> None:
        welcome_frame = await self._perform_handshake(ws)
        loop = asyncio.get_running_loop()

        self.welcome_payload = welcome_frame
        self._ws = ws
        last_rx = loop.time()

        notif_queue: Any = _BoundedNotifQueue(
            max_size=_MAX_NOTIF_QUEUE_SIZE, plugin_id=self.config.plugin_id
        )

        def activate(*, observe_welcome: bool = True) -> None:
            if observe_welcome:
                self._observe_module_switch(welcome_frame)
            self._connected = True
            notif_queue.put_nowait(("on_connect", welcome_frame))
            self._connected_event.set()

        # Opt-in chat clients handle config.update before resuming any existing
        # long poll. Older hosts and non-chat plugins still activate on welcome.
        waiting_for_config = (
            "chat_config_sync" in self.config.capabilities
            and welcome_frame.get("chat_config_sync") is True
        )
        sync_deadline = last_rx + self.handshake_timeout
        if not waiting_for_config:
            activate()

        async def _reader() -> None:
            nonlocal last_rx, waiting_for_config
            synced_enabled: bool | None = None
            status_probe: str | None = None
            while not self._stop_event.is_set():
                now = loop.time()
                remaining = max(0.01, self.idle_timeout - (now - last_rx))
                if waiting_for_config:
                    if now >= sync_deadline:
                        raise PluginRpcError("plugin_handshake_timeout")
                    remaining = min(remaining, sync_deadline - now)
                try:
                    async with asyncio.timeout(remaining):
                        raw = await self._ws_recv(ws)
                except TimeoutError:
                    if (loop.time() - last_rx) >= self.idle_timeout:
                        raise PluginRpcError("plugin_idle_timeout") from None
                    continue

                last_rx = loop.time()
                frame = decode_ws_json_frame(raw, self.max_frame_bytes)
                if waiting_for_config and frame.get("type") == "module.switch":
                    if not isinstance(frame.get("enabled"), bool):
                        raise PluginRpcError("plugin_invalid_handshake")
                    synced_enabled = frame["enabled"]
                    self._observe_module_switch(frame)
                    continue
                if waiting_for_config and frame.get("type") == "chat.ready":
                    if synced_enabled is None or status_probe is not None:
                        raise PluginRpcError("plugin_invalid_handshake")
                    # A status frame with no fields changes nothing. The kernel
                    # acknowledges it only after all admission-time saves settle.
                    status_probe = uuid.uuid4().hex
                    await self._ws_send(ws, {"type": "plugin.status", "id": status_probe})
                    continue
                if (
                    waiting_for_config
                    and status_probe is not None
                    and frame.get("type") == "plugin.status.ack"
                    and frame.get("id") == status_probe
                ):
                    if frame.get("ok") is not True:
                        raise PluginRpcError("plugin_invalid_handshake")
                    welcome_frame["enabled"] = synced_enabled
                    waiting_for_config = False
                    activate(observe_welcome=False)
                    continue
                await self._dispatch_session_frame(ws, frame, notif_queue)

        async def _heartbeat() -> None:
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self.config.heartbeat_seconds
                    )
                    return
                except TimeoutError:
                    pass
                self._evict_expired_blobs()
                await self._ws_send(ws, {"type": "ping", "ts": time.time()})

        notif_task = asyncio.create_task(self._run_notifications(notif_queue))
        reader_task = asyncio.create_task(_reader())
        heartbeat_task = asyncio.create_task(_heartbeat())
        try:
            done, _ = await asyncio.wait(
                [reader_task, heartbeat_task, notif_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in done:
                if not t.cancelled():
                    t.result()
        finally:
            self._connected = False
            self._connected_event.clear()
            self._ws = None
            self._fail_pending_kernel_rpcs("plugin_disconnected")
            self._clear_blobs()
            for task in (reader_task, heartbeat_task, notif_task, *list(self._rpc_tasks)):
                if not task.done():
                    task.cancel()
            await asyncio.gather(
                reader_task,
                heartbeat_task,
                notif_task,
                *list(self._rpc_tasks),
                return_exceptions=True,
            )
            self._rpc_tasks.clear()

    def _open_connection(self) -> Any:
        headers = self._auth_headers()
        if self._connect_factory is None:
            return ws_connect(
                self.config.ws_url,
                additional_headers=headers,
                ping_interval=None,
                ping_timeout=None,
                open_timeout=self.handshake_timeout,
                close_timeout=3.0,
                max_size=self.max_frame_bytes,
                max_queue=16,
                compression=None,
                proxy=None,
            )

        sig = inspect.signature(self._connect_factory)
        params = sig.parameters
        has_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        positional = [
            p
            for p in params.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if "headers" in params:
            return self._connect_factory(self.config.ws_url, headers=headers)
        if "additional_headers" in params or has_kwargs:
            return self._connect_factory(self.config.ws_url, additional_headers=headers)
        if len(positional) >= 2 or any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values()
        ):
            return self._connect_factory(self.config.ws_url, headers)
        return self._connect_factory(self.config.ws_url)

    async def run_forever(self) -> None:
        """Connect and maintain the reverse-WS session with bounded exponential backoff."""
        self._stop_event.clear()
        min_delay = min(self.config.reconnect_min, self.config.reconnect_max)
        max_delay = max(self.config.reconnect_min, self.config.reconnect_max)
        delay = min_delay

        while not self._stop_event.is_set():
            connected_at = asyncio.get_running_loop().time()
            close_code: int | None = None
            ws_ref: Any = None
            try:
                conn = self._open_connection()
                if hasattr(conn, "__aenter__"):
                    async with conn as ws:
                        ws_ref = ws
                        self._connecting_ws = ws
                        try:
                            await self._serve_session(ws)
                        finally:
                            self._connecting_ws = None
                else:
                    ws = await conn if inspect.isawaitable(conn) else conn
                    ws_ref = ws
                    self._connecting_ws = ws
                    try:
                        await self._serve_session(ws)
                    finally:
                        self._connecting_ws = None
                        await self._ws_close(ws, 1000)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                close_code = _extract_close_code(exc, ws_ref)
                if close_code == 1008:
                    log.warning(
                        "event=plugin_ws_rejected plugin=%s code=1008",
                        self.config.plugin_id,
                    )
                else:
                    log.info(
                        "event=plugin_ws_reconnect plugin=%s err=%s code=%s",
                        self.config.plugin_id,
                        type(exc).__name__,
                        close_code,
                    )
            else:
                close_code = _extract_close_code(None, ws_ref)
                if close_code == 1008:
                    log.warning(
                        "event=plugin_ws_rejected plugin=%s code=1008",
                        self.config.plugin_id,
                    )

            if self._stop_event.is_set():
                break

            if (asyncio.get_running_loop().time() - connected_at) > max(60.0, max_delay * 2.0):
                delay = min_delay

            sleep_for, next_delay = compute_backoff_step(
                delay,
                max_delay=max_delay,
                min_delay=min_delay,
                rng=self._rng,
            )
            self.backoff_history.append(sleep_for)
            if len(self.backoff_history) > 64:
                self.backoff_history.pop(0)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_for)
            except TimeoutError:
                pass
            delay = next_delay

    run = run_forever

    async def start(self) -> None:
        """Start the background connection loop if not already running."""
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._stop_event.clear()
        self._runner_task = asyncio.create_task(
            self.run_forever(),
            name=f"hakimi-plugin:{self.config.plugin_id}",
        )

    async def wait_connected(self, timeout: float | None = None) -> bool:  # noqa: ASYNC109
        """Wait until the WebSocket handshake completes and the session is connected."""
        if self.connected:
            return True
        if timeout is None:
            await self._connected_event.wait()
            return self.connected
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=timeout)
            return self.connected
        except TimeoutError:
            return False

    async def stop(self) -> None:
        """Gracefully close active session and stop reconnect loop."""
        self._stop_event.set()
        self._connected = False
        self._connected_event.clear()
        self._fail_pending_kernel_rpcs("plugin_disconnected")
        self._clear_blobs()
        ws = self._ws or self._connecting_ws
        if ws is not None:
            await self._ws_close(ws, 1000)
        task = self._runner_task
        if task is not None:
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
            if task is not asyncio.current_task():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            self._runner_task = None

    async def __aenter__(self) -> HakimiPluginClient:
        await self.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.stop()


__all__ = [
    "_ACTION_NAME_RE",
    "_CODE_RE",
    "_CONTROL_NOTIF_KINDS",
    "_DEFAULT_MAX_FRAME_BYTES",
    "_MAX_NOTIF_QUEUE_SIZE",
    "_PLUGIN_ID_RE",
    "_UNSET",
    "_VALID_WINDOWS",
    "ActionSpec",
    "HakimiPluginClient",
    "OutputCapKey",
    "PluginBlobStore",
    "PluginRpcError",
    "PluginRuntimeConfig",
    "ThinkingLevel",
    "ThinkingSceneSpec",
    "_BoundedNotifQueue",
    "_InboundBlobTransfer",
    "_OutboundBlobEntry",
    "_as_result_dict",
    "_extract_close_code",
    "_invoke_callback",
    "_no_duplicate_keys",
    "_reject_constant",
    "compute_backoff_step",
    "decode_ws_json_frame",
]
