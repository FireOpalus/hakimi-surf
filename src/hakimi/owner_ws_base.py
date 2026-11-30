"""Shared base class and wire/media primitives for Owner realtime reverse-WS hubs."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import time
import uuid
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
from pydantic import BaseModel

from .media import ModelImage, normalize_image
from .models import Message
from .security import Rejected, clean_text, configured_secrets, safe_output
from .social import owner_target
from .sqlite_ddl import exec_ddl_statements

log = logging.getLogger("hakimi")

SILENT_TOKEN = "[SILENT]"
_MAX_BASE64_FRAME_CHARS = 2_800_000
_FRAME_DECODE_CONCURRENCY = 2
_FRAME_DECODE_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()
_TURN_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_REJECT_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")
_UNSET: Any = object()


def _frame_decode_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _FRAME_DECODE_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_FRAME_DECODE_CONCURRENCY)
        _FRAME_DECODE_SEMAPHORES[loop] = sem
    return sem


def consume_task_exception(
    task: asyncio.Task[Any], *, event_name: str = "owner_ws_bg_task_error"
) -> None:
    """Safely retrieve and debug-log exceptions from detached background tasks."""
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        log.debug("event=%s exc=%s", event_name, type(exc).__name__)


def strip_markdown_noise(text: str) -> str:
    """Strip common Markdown formatting tokens from spoken/overlay output."""
    cleaned = text.replace("**", "").replace("__", "").replace("`", "")
    cleaned = re.sub(r"(?m)^[ \t]*#{1,6}[ \t]*", "", cleaned)
    cleaned = re.sub(r"(?m)^[ \t]*[-*+][ \t]+", "", cleaned)
    return cleaned


def clean_spoken_text(text: str, secrets: list[str], *, limit: int = 240) -> str:
    """Normalize Markdown/whitespace and scrub secrets for spoken or overlay output."""
    normalized = " ".join(clean_text(strip_markdown_noise(text)).split())
    return safe_output(normalized, secrets, limit=limit)


def normalize_turn_id(raw: Any, *, fallback_prefix: str = "") -> str:
    """Validate an incoming turn_id or mint a short safe random identifier."""
    cleaned = str(raw or "").strip()
    if _TURN_ID_RE.fullmatch(cleaned):
        return cleaned
    return f"{fallback_prefix}{uuid.uuid4().hex[:12]}"


def rejected_reason(exc: Rejected, fallback: str) -> str:
    """Extract a safe machine-readable reason code from a Rejected exception."""
    code = str(exc).strip()
    return code if _REJECT_CODE_RE.fullmatch(code) else fallback


def decode_ws_json_frame(
    raw: str | bytes, limit: int, *, error_prefix: str = "screen"
) -> dict[str, Any]:
    """Decode and strictly validate one JSON object WebSocket frame."""
    try:
        size = len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
    except UnicodeError:
        raise Rejected(f"{error_prefix}_invalid_json") from None
    if size > limit:
        raise Rejected(f"{error_prefix}_frame_too_large")

    def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in items:
            if k in obj:
                raise Rejected(f"{error_prefix}_invalid_json")
            obj[k] = v
        return obj

    try:
        val = json.loads(
            raw,
            object_pairs_hook=_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
        if not isinstance(val, dict):
            raise ValueError
        return val
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise Rejected(f"{error_prefix}_invalid_json") from None


def decode_b64_frames(
    raw_frames: Any,
    max_frames: int,
    settings: Any,
    *,
    error_prefix: str = "screen",
) -> list[ModelImage]:
    """Decode up to 2 base64 image payloads into normalized in-memory ModelImages."""
    if not raw_frames:
        return []
    if not isinstance(raw_frames, list):
        raise Rejected(f"{error_prefix}_invalid_frames")
    if len(raw_frames) > 2:
        raise Rejected(f"{error_prefix}_too_many_frames")
    out: list[ModelImage] = []
    for item in raw_frames[: max(1, min(int(max_frames), 2))]:
        raw_b64 = item.get("data") if isinstance(item, dict) else item
        if not isinstance(raw_b64, str) or not raw_b64.strip():
            raise Rejected(f"{error_prefix}_invalid_frames")
        b64 = raw_b64.strip()
        if b64.startswith("data:"):
            _, _, b64 = b64.partition(",")
        elif b64.startswith("base64://"):
            b64 = b64[9:]
        if not b64 or len(b64) > _MAX_BASE64_FRAME_CHARS:
            raise Rejected(f"{error_prefix}_frame_too_large")
        try:
            decoded = base64.b64decode(b64, validate=True)
        except (ValueError, binascii.Error):
            raise Rejected(f"{error_prefix}_invalid_frames") from None
        if not decoded or len(decoded) > settings.image_max_bytes:
            raise Rejected(f"{error_prefix}_frame_too_large")
        out.append(
            normalize_image(
                decoded,
                settings.image_max_pixels,
                standard_max_edge=1024,
                tall_max_edge=1024,
            )
        )
    return out


async def decode_b64_frames_async(
    raw_frames: Any,
    max_frames: int,
    settings: Any,
    *,
    error_prefix: str = "screen",
    _decoder: Callable[..., list[ModelImage]] | None = None,
) -> list[ModelImage]:
    """Decode base64 frames off the event loop behind a bounded concurrency semaphore."""
    if not raw_frames:
        return []
    decoder = decode_b64_frames if _decoder is None else _decoder
    async with _frame_decode_semaphore():
        return await asyncio.to_thread(
            decoder,
            raw_frames,
            max_frames,
            settings,
            error_prefix=error_prefix,
        )


async def cancel_task_with_timeout(
    task: asyncio.Task[Any] | None,
    cancel_event: asyncio.Event | None,
    *,
    wait_seconds: float = 2.0,
) -> None:
    """Signal a cooperative cancel event and cancel/await a background task with timeout."""
    if cancel_event is not None:
        cancel_event.set()
    if task is not None and not task.done():
        task.cancel()
        try:
            async with asyncio.timeout(wait_seconds):
                await asyncio.gather(task, return_exceptions=True)
        except TimeoutError:
            pass


@dataclass
class OwnerWsPeer:
    """Base connection state for an authenticated reverse-WebSocket peer."""

    receive: Callable[[], Any]
    send: Callable[[str], Any]
    close: Callable[[int], Any]
    runner: asyncio.Task[Any]
    source_ip: str
    adapter_id: str
    client_id: str
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    closed: bool = False


class OwnerWsBase[ConfigT: BaseModel, PeerT: OwnerWsPeer]:
    """Shared lifecycle, encrypted config, owner-identity, and WS plumbing for realtime hubs."""

    _config_model: type[ConfigT]
    _peer_cls: type[PeerT]
    _config_key: str
    _vault_ctx_cfg: str
    _schema_ddl: str | None = None
    _filter_config_fields: bool = False
    _ws_error_prefix: str
    _owner_event_prefix: str
    _owner_subject_prefix: str
    _bg_task_error_event: str
    _connected_metric: str
    _disconnected_metric: str
    _ws_enabled_attr: str
    _ws_token_attr: str
    _ws_max_frame_bytes_attr: str

    def __init__(
        self,
        settings: Any,
        store: Any,
        service: Any,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.s = settings
        self.store = store
        self.service = service
        self.clock = clock
        self.config: ConfigT = self._config_model()
        self.overridden = False
        self.initialized = False
        self._init_lock = asyncio.Lock()
        self.peer_lock = asyncio.Lock()
        self._peer: PeerT | None = None
        self._retired: set[asyncio.Task[Any]] = set()
        self.source_ip: str | None = None
        self.connected_at: float | None = None

    def _consume_task_exception(self, task: asyncio.Task[Any]) -> None:
        consume_task_exception(task, event_name=self._bg_task_error_event)

    def _record_metric(self, event_name: str) -> None:
        if hasattr(self.service, "record"):
            self.service.record(event_name)

    def _active_secrets(self) -> list[str]:
        return (
            list(self.service.secrets)
            if getattr(self.service, "secrets", None)
            else configured_secrets(self.s)
        )

    @staticmethod
    def _is_peer_online(peer: OwnerWsPeer | None) -> bool:
        return bool(peer is not None and peer.ready.is_set() and not peer.closed)

    def _is_ws_configured(self) -> bool:
        enabled = bool(getattr(self.s, self._ws_enabled_attr, False))
        token_obj = getattr(self.s, self._ws_token_attr, None)
        token = token_obj.get_secret_value() if token_obj is not None else ""
        return bool(enabled and len(token) >= 32)

    def _resolve_owner_identity(self) -> tuple[str, str, str] | None:
        """Resolve Owner platform/bot/user strictly from protocol-level configured bindings."""
        preferred = getattr(self.s, "owner_delivery_platform", "onebot") or "onebot"
        bindings = getattr(self.s, "social_owner_bindings", None) or {}
        ordered: list[str] = [preferred]
        if "onebot" not in ordered:
            ordered.append("onebot")
        for plat in bindings:
            if plat not in ordered and plat != "qq":
                ordered.append(plat)
        now = self.clock()
        event_id = f"{self._owner_event_prefix}-owner"
        for plat in ordered:
            msg = owner_target(self.s, plat, now, event_id)
            if msg is not None:
                return msg.platform, msg.bot_id, msg.user_id
        for plat in ordered:
            if plat == "onebot":
                if getattr(self.s, "owner_qq_id", ""):
                    return "onebot", getattr(self.s, "onebot_self_id", ""), self.s.owner_qq_id
            elif plat != "qq":
                binding = bindings.get(plat)
                if binding is not None:
                    return plat, binding.bot_id, binding.user_id
        if getattr(self.s, "owner_qq_id", ""):
            return "onebot", getattr(self.s, "onebot_self_id", ""), self.s.owner_qq_id
        return None

    def _owner_subject(self, platform: str, user_id: str) -> str:
        if platform == "onebot":
            return f"{self._owner_subject_prefix}:owner:{user_id}"
        return f"{self._owner_subject_prefix}:owner:{platform}:{user_id}"

    def _build_owner_message(
        self,
        platform: str,
        bot_id: str,
        user_id: str,
        *,
        text: str,
        now: float,
    ) -> Message:
        return Message(
            platform=platform,
            bot_id=bot_id,
            event_id=f"{self._owner_event_prefix}-{uuid.uuid4().hex[:12]}",
            user_id=user_id,
            kind="private",
            conversation_id=user_id,
            text=text,
            addressed=True,
            created_at=now,
            sender_nickname="BOISER",
        )

    def _world_state_snapshot(self) -> dict[str, Any] | None:
        ws = getattr(self.service, "world_state", None)
        if ws is not None and getattr(ws, "current", None) is not None:
            return {
                "mood": ws.current.mood,
                "energy": ws.current.energy,
            }
        return None

    async def _recall_owner_context(
        self,
        owner_msg: Message,
        query: str,
        *,
        mode: str,
        now: float,
        include_world_state: bool = False,
    ) -> dict[str, Any]:
        """Recall read-only Owner memory context (never mutates Antigravity_Memory)."""
        ctx: dict[str, Any] = {}
        hub = getattr(self.service, "memory_hub", None)
        if hub is not None and hasattr(hub, "recall_context"):
            try:
                recalled = await hub.recall_context(owner_msg, query, mode=mode, now=now)
                if isinstance(recalled, dict):
                    ctx.update(recalled)
            except Exception:
                pass
        if include_world_state:
            ws_snap = self._world_state_snapshot()
            if ws_snap is not None:
                ctx["world_state"] = ws_snap
        return ctx

    async def initialize(self) -> None:
        if self.initialized:
            return
        async with self._init_lock:
            if self.initialized:
                return
            if self._schema_ddl is not None:
                async with self.store.transaction():
                    await exec_ddl_statements(self.store.db, self._schema_ddl)
                    row = await self.store.one(
                        "SELECT payload FROM admin_config WHERE key=?", (self._config_key,)
                    )
            else:
                async with self.store.lock:
                    row = await self.store.one(
                        "SELECT payload FROM admin_config WHERE key=?", (self._config_key,)
                    )
            if row and row[0]:
                try:
                    data = self.store.vault.open(self._vault_ctx_cfg, row[0])
                    if self._filter_config_fields and isinstance(data, dict):
                        data = {
                            k: v for k, v in data.items() if k in self._config_model.model_fields
                        }
                    self.config = self._config_model.model_validate(data)
                    self.overridden = True
                except Exception:
                    self.config = self._config_model()
                    self.overridden = False
            self.initialized = True

    def _base_status_summary(
        self, peer: PeerT | None = _UNSET, *, online: bool | None = None
    ) -> dict[str, Any]:
        target: PeerT | None = self._peer if peer is _UNSET else peer
        is_online = self._is_peer_online(target) if online is None else online
        return {
            "online": is_online,
            "ws_configured": self._is_ws_configured(),
            "adapter_id": target.adapter_id if is_online and target else None,
            "client_id": target.client_id if is_online and target else None,
            "source_ip": target.source_ip if is_online and target else None,
            "connected_at": self.connected_at if is_online else None,
        }

    def status_summary(self) -> dict[str, Any]:
        return self._base_status_summary()

    def _base_admin_status(self, summary: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            **(self.status_summary() if summary is None else summary),
            "timezone": self.s.bot_timezone,
            "source": "sqlite" if self.overridden else "default",
            "config": self.config.model_dump(),
        }

    async def admin_status(self) -> dict[str, Any]:
        await self.initialize()
        return self._base_admin_status()

    async def _after_config_updated(self, peer: PeerT | None) -> None:
        return None

    async def set_config(self, update: ConfigT | None) -> dict[str, Any]:
        await self.initialize()
        if update is None:
            self.config = self._config_model()
            self.overridden = False
            async with self.store.transaction():
                await self.store.db.execute(
                    "DELETE FROM admin_config WHERE key=?", (self._config_key,)
                )
        else:
            self.config = self._config_model.model_validate(update.model_dump())
            self.overridden = True
            sealed = self.store.vault.seal(self._vault_ctx_cfg, self.config.model_dump())
            async with self.store.transaction():
                await self.store.db.execute(
                    "INSERT OR REPLACE INTO admin_config VALUES (?,?)",
                    (self._config_key, sealed),
                )
        peer = self._peer
        await self._after_config_updated(peer)
        if self._is_peer_online(peer) and peer is not None:
            await self._send_frame(
                peer, {"type": "config.sync", "config": self.config.model_dump()}
            )
        return await self.admin_status()

    async def disconnect_active(self, reason: str = "admin_disconnect") -> dict[str, Any]:
        await self.initialize()
        async with self.peer_lock:
            peer = self._peer
        if peer is not None:
            await self._retire_peer(peer, reason=reason)
        return await self.admin_status()

    def _before_close(self) -> None:
        return None

    async def close(self) -> None:
        self._before_close()
        async with self.peer_lock:
            peer = self._peer
            self._peer = None
        if peer is not None:
            await self._retire_peer(peer, reason="service_stop")
        retired = list(self._retired)
        if retired:
            await asyncio.gather(*retired, return_exceptions=True)

    async def _send_frame(self, peer: OwnerWsPeer, frame: dict[str, Any]) -> None:
        if peer.closed:
            return
        payload = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
        async with peer.send_lock:
            if peer.closed:
                return
            try:
                async with asyncio.timeout(5.0):
                    await peer.send(payload)
            except Exception:
                pass

    async def _on_retire_peer(self, peer: PeerT, *, reason: str) -> None:
        return None

    async def _retire_peer(self, peer: PeerT, *, reason: str = "replaced") -> None:
        peer.closed = True
        peer.ready.clear()
        await self._on_retire_peer(peer, reason=reason)
        try:
            async with asyncio.timeout(2.0):
                await peer.close(1012)
        except Exception:
            pass
        if peer.runner is not asyncio.current_task() and not peer.runner.done():
            peer.runner.cancel()

    def _decode_incoming_frame(self, raw: str | bytes) -> dict[str, Any]:
        limit = int(getattr(self.s, self._ws_max_frame_bytes_attr))
        return decode_ws_json_frame(raw, limit, error_prefix=self._ws_error_prefix)

    def _on_peer_attached(self, peer: PeerT) -> None:
        return None

    async def _on_peer_disconnecting(self, peer: PeerT) -> None:
        return None

    def _on_peer_detached(self, peer: PeerT) -> None:
        return None

    async def _handle_frame(self, peer: PeerT, typ: str, frame: dict[str, Any]) -> None:
        await self._send_frame(
            peer, {"type": "error", "reason": f"{self._ws_error_prefix}_unknown_frame"}
        )

    async def serve(
        self,
        receive: Callable[[], Any],
        send: Callable[[str], Any],
        close: Callable[[int], Any],
        *,
        source_ip: str = "unknown",
        adapter_id: str = "unknown",
        client_id: str = "unknown",
    ) -> None:
        await self.initialize()
        peer = self._peer_cls(
            receive=receive,
            send=send,
            close=close,
            runner=asyncio.current_task(),  # type: ignore[arg-type]
            source_ip=source_ip,
            adapter_id=adapter_id,
            client_id=client_id,
        )
        async with self.peer_lock:
            old = self._peer
            self._peer = peer
            self.source_ip = source_ip
            self.connected_at = self.clock()
            self._on_peer_attached(peer)
            if old is not None:
                retire = asyncio.create_task(self._retire_peer(old, reason="superseded"))
                self._retired.add(retire)

                def _on_retire_done(t: asyncio.Task[Any]) -> None:
                    self._retired.discard(t)
                    self._consume_task_exception(t)

                retire.add_done_callback(_on_retire_done)
            peer.ready.set()
        self._record_metric(self._connected_metric)
        try:
            while not peer.closed:
                try:
                    raw = await receive()
                except Exception:
                    break
                frame = self._decode_incoming_frame(raw)
                typ = str(frame.get("type") or "").strip()
                if typ == "ping":
                    await self._send_frame(peer, {"type": "pong", "ts": self.clock()})
                else:
                    await self._handle_frame(peer, typ, frame)
        except asyncio.CancelledError:
            raise
        except Rejected as exc:
            await self._send_frame(peer, {"type": "error", "reason": str(exc)})
        finally:
            peer.closed = True
            peer.ready.clear()
            await self._on_peer_disconnecting(peer)
            with anyio.CancelScope(shield=True):
                async with self.peer_lock:
                    if peer is self._peer:
                        self._peer = None
                        self.source_ip = None
                        self._on_peer_detached(peer)
                self._record_metric(self._disconnected_metric)
                try:
                    async with asyncio.timeout(2.0):
                        await close(1012)
                except Exception:
                    pass
