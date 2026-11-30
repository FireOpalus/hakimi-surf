"""Owner-private standalone screen-watching perception service (strictly RAM-only frames)."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
from pydantic import BaseModel, ConfigDict, Field

from .media import ModelImage
from .models import Message
from .modules.base import sanitize_sensor_text
from .owner_ws_base import (
    _FRAME_DECODE_CONCURRENCY,
    SILENT_TOKEN,
    OwnerWsBase,
    OwnerWsPeer,
    cancel_task_with_timeout,
    clean_spoken_text,
    decode_b64_frames,
    decode_ws_json_frame,
    normalize_turn_id,
    rejected_reason,
    strip_markdown_noise,
)
from .owner_ws_base import decode_b64_frames_async as _decode_b64_frames_async_base
from .security import Rejected
from .work_usage import model_work

_CONFIG_KEY = "screen_watch_config"
_VAULT_CTX_CFG = "admin:screen_watch_config"
_SILENT_TOKEN = SILENT_TOKEN

__all__ = [
    "_FRAME_DECODE_CONCURRENCY",
    "ScreenWatch",
    "ScreenWatchConfig",
    "decode_b64_frames",
    "decode_b64_frames_async",
    "decode_ws_json_frame",
    "strip_markdown_noise",
]


class ScreenWatchConfig(BaseModel):
    """Hot-configurable privacy and commentary settings for screen watching."""

    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = True
    proactive_commentary_enabled: bool = True
    min_pulse_interval_seconds: int = Field(default=25, ge=10, le=300)
    max_frames_per_query: int = Field(default=2, ge=1, le=2)
    frame_ttl_seconds: int = Field(default=15, ge=5, le=60)
    deliver_to_qq_when_no_voice: bool = False


async def decode_b64_frames_async(
    raw_frames: Any,
    max_frames: int,
    settings: Any,
    *,
    error_prefix: str = "screen",
) -> list[ModelImage]:
    """Decode base64 frames off the event loop behind a bounded concurrency semaphore."""
    return await _decode_b64_frames_async_base(
        raw_frames,
        max_frames,
        settings,
        error_prefix=error_prefix,
        _decoder=decode_b64_frames,
    )


@dataclass(frozen=True)
class _BufferedFrame:
    captured_at: float
    received_at: float
    game_title: str
    change_score: float
    image: ModelImage


@dataclass
class _ScreenPeer(OwnerWsPeer):
    commentary_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_commentary_task: asyncio.Task[Any] | None = None
    active_commentary_cancel: asyncio.Event | None = None


class ScreenWatch(OwnerWsBase[ScreenWatchConfig, _ScreenPeer]):
    """Owner-private visual perception hub with short-TTL RAM-only frame buffering."""

    _config_model = ScreenWatchConfig
    _peer_cls = _ScreenPeer
    _config_key = _CONFIG_KEY
    _vault_ctx_cfg = _VAULT_CTX_CFG
    _schema_ddl = None
    _filter_config_fields = False
    _ws_error_prefix = "screen"
    _owner_event_prefix = "sw"
    _owner_subject_prefix = "screen"
    _bg_task_error_event = "screen_watch_bg_task_error"
    _connected_metric = "screen_watch_connected"
    _disconnected_metric = "screen_watch_disconnected"
    _ws_enabled_attr = "screen_ws_enabled"
    _ws_token_attr = "screen_ws_token"
    _ws_max_frame_bytes_attr = "screen_ws_max_frame_bytes"

    def __init__(
        self,
        settings: Any,
        store: Any,
        service: Any,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(settings, store, service, clock=clock)
        self._frames: deque[_BufferedFrame] = deque(maxlen=6)
        self._recent_commentaries: deque[dict[str, Any]] = deque(maxlen=12)
        self._paused: bool = False
        self._game_title: str = ""
        self._window_title: str = ""
        self._last_commentary_at: float = 0.0
        self.frames_received: int = 0
        self.routed_voice_count: int = 0
        self.standalone_commentary_count: int = 0

    def _prune_frames(self, now: float) -> None:
        ttl = float(self.config.frame_ttl_seconds)
        while self._frames and (now - self._frames[0].received_at) > ttl:
            self._frames.popleft()

    def clear_frames(self) -> int:
        """Immediately wipe all buffered screen frames from RAM."""
        count = len(self._frames)
        self._frames.clear()
        return count

    def note_spoken(self, now: float | None = None) -> None:
        """Reset proactive screen commentary cooldown after a spoken reply."""
        ts = self.clock() if now is None else float(now)
        self._last_commentary_at = max(self._last_commentary_at, ts)

    def latest_frames(
        self,
        *,
        max_age: float | None = None,
        limit: int | None = None,
        owner_only: bool = True,
        now: float | None = None,
    ) -> tuple[list[ModelImage], str]:
        """Return fresh RAM-buffered Owner screen frames (never exposed outside Owner scope)."""
        if (
            not owner_only
            or not self.config.enabled
            or self._paused
            or self._resolve_owner_identity() is None
        ):
            return [], ""
        ts = self.clock() if now is None else float(now)
        self._prune_frames(ts)
        if not self._frames:
            return [], self._game_title
        effective_ttl = float(self.config.frame_ttl_seconds)
        if max_age is not None:
            effective_ttl = min(effective_ttl, max(0.0, float(max_age)))
        cap = max(1, min(int(limit or self.config.max_frames_per_query), 2))
        eligible = [f for f in self._frames if (ts - f.received_at) <= effective_ttl]
        if not eligible:
            return [], self._game_title
        selected = eligible[-cap:]
        game = self._game_title or selected[-1].game_title
        return [f.image for f in selected], game

    def status_summary(self) -> dict[str, Any]:
        now = self.clock()
        self._prune_frames(now)
        peer = self._peer
        online = self._is_peer_online(peer)
        return {
            **self._base_status_summary(peer, online=online),
            "paused": self._paused if online else False,
            "game_title": self._game_title if online else "",
            "window_title": self._window_title if online else "",
            "buffered_frames": len(self._frames),
            "frames_received": self.frames_received,
            "routed_voice_count": self.routed_voice_count,
            "standalone_commentary_count": self.standalone_commentary_count,
        }

    async def admin_status(self) -> dict[str, Any]:
        await self.initialize()
        return {
            **self._base_admin_status(),
            "recent_commentaries": list(self._recent_commentaries),
        }

    async def _after_config_updated(self, peer: _ScreenPeer | None) -> None:
        if not self.config.enabled:
            self.clear_frames()
            if peer is not None:
                await self._cancel_active_commentary(peer)

    async def clear_frames_admin(self) -> dict[str, Any]:
        await self.initialize()
        self.clear_frames()
        return await self.admin_status()

    def _before_close(self) -> None:
        self._reset_watch_state()

    async def _cancel_active_commentary(self, peer: _ScreenPeer) -> None:
        await cancel_task_with_timeout(peer.active_commentary_task, peer.active_commentary_cancel)
        peer.active_commentary_task = None
        peer.active_commentary_cancel = None

    async def _on_retire_peer(self, peer: _ScreenPeer, *, reason: str) -> None:
        await self._cancel_active_commentary(peer)
        if peer is self._peer:
            self.clear_frames()

    def _make_owner_message(self, now: float) -> Message:
        owner_ident = self._resolve_owner_identity()
        if owner_ident is not None:
            platform, bot_id, user_id = owner_ident
        else:
            platform, bot_id, user_id = (
                "onebot",
                getattr(self.s, "onebot_self_id", ""),
                getattr(self.s, "owner_qq_id", ""),
            )
        return self._build_owner_message(platform, bot_id, user_id, text="[独立看屏脉冲]", now=now)

    async def _gather_owner_context(self, owner_msg: Message, now: float) -> dict[str, Any]:
        return await self._recall_owner_context(
            owner_msg, "", mode="screen", now=now, include_world_state=True
        )

    async def _run_standalone_commentary(
        self,
        peer: _ScreenPeer,
        *,
        tid: str,
        frames: list[ModelImage],
        game_title: str,
        window_title: str,
        change_score: float,
        cancel_event: asyncio.Event,
    ) -> None:
        secrets = self._active_secrets()
        now = self.clock()
        owner_msg = self._make_owner_message(now)
        payload: dict[str, Any] = {
            "event_kind": "screen_watch",
            "game_title": game_title,
            "window_title": window_title,
            "change_score": change_score,
            "allow_silent": True,
            "recent_commentaries": [c["text"] for c in list(self._recent_commentaries)[:4]],
        }
        payload.update(await self._gather_owner_context(owner_msg, now))

        subject = self._owner_subject(owner_msg.platform, owner_msg.user_id)
        try:
            with model_work("screen.watch", tid, independent=True):
                raw = await self.service.ai.generate(
                    payload,
                    subject,
                    scenario="screen.watch",
                    budget_lane="proactive",
                    images=frames or None,
                    message=owner_msg,
                    audit_source="production",
                    cancel_event=cancel_event,
                )
            if cancel_event.is_set():
                raise asyncio.CancelledError
            trimmed = str(raw or "").strip()
            if not trimmed or trimmed.upper() == _SILENT_TOKEN:
                await self._send_frame(
                    peer,
                    {
                        "type": "commentary.result",
                        "turn_id": tid,
                        "status": "silent",
                        "reason": "no_comment",
                    },
                )
                return

            clean_reply = clean_spoken_text(trimmed, secrets, limit=240)
            delivered_qq = False
            proactive = getattr(self.service, "proactive", None)
            if self.config.deliver_to_qq_when_no_voice and proactive is not None:
                try:
                    await proactive.enqueue("screen_watch", clean_reply, expires=now + 300)
                    delivered_qq = True
                except Exception:
                    delivered_qq = False

            self.standalone_commentary_count += 1
            self._recent_commentaries.appendleft(
                {
                    "at": round(now, 3),
                    "game_title": game_title,
                    "channel": "qq_dm" if delivered_qq else "overlay",
                    "text": clean_reply,
                }
            )
            await self._send_frame(
                peer,
                {
                    "type": "commentary.ready",
                    "turn_id": tid,
                    "text": clean_reply,
                    "game_title": game_title,
                    "delivered_qq": delivered_qq,
                },
            )
            await self._send_frame(
                peer,
                {
                    "type": "commentary.result",
                    "turn_id": tid,
                    "status": "sent_qq" if delivered_qq else "overlay",
                },
            )
        except asyncio.CancelledError:
            with anyio.CancelScope(shield=True):
                await self._send_frame(
                    peer,
                    {
                        "type": "commentary.result",
                        "turn_id": tid,
                        "status": "cancelled",
                        "reason": "watch_paused_or_stopped",
                    },
                )
            raise
        except Rejected as exc:
            reason = rejected_reason(exc, "screen_watch_rejected")
            await self._send_frame(
                peer,
                {"type": "commentary.result", "turn_id": tid, "status": "error", "reason": reason},
            )
        except Exception:
            self._record_metric("screen_watch_pulse_failed")
            await self._send_frame(
                peer,
                {
                    "type": "commentary.result",
                    "turn_id": tid,
                    "status": "error",
                    "reason": "screen_watch_pulse_failed",
                },
            )

    async def _handle_commentary_request(
        self,
        peer: _ScreenPeer,
        *,
        tid: str,
        change_score: float,
        now: float,
    ) -> None:
        if self._resolve_owner_identity() is None:
            await self._send_frame(
                peer,
                {
                    "type": "commentary.result",
                    "turn_id": tid,
                    "status": "skipped",
                    "reason": "owner_not_configured",
                },
            )
            return
        if not self.config.proactive_commentary_enabled:
            await self._send_frame(
                peer,
                {
                    "type": "commentary.result",
                    "turn_id": tid,
                    "status": "skipped",
                    "reason": "proactive_disabled",
                },
            )
            return
        if now - self._last_commentary_at < self.config.min_pulse_interval_seconds:
            await self._send_frame(
                peer,
                {
                    "type": "commentary.result",
                    "turn_id": tid,
                    "status": "skipped",
                    "reason": "cooldown",
                },
            )
            return
        query_frames, effective_game = self.latest_frames(owner_only=True, now=now)
        if not query_frames:
            await self._send_frame(
                peer,
                {
                    "type": "commentary.result",
                    "turn_id": tid,
                    "status": "skipped",
                    "reason": "no_frames",
                },
            )
            return

        vc = getattr(self.service, "voice_companion", None)
        if (
            vc is not None
            and hasattr(vc, "has_active_owner_session")
            and vc.has_active_owner_session()
        ):
            outcome = await vc.trigger_screen_commentary(
                query_frames, game_title=effective_game, turn_id=tid
            )
            if outcome == "dispatched":
                self._last_commentary_at = now
                self.routed_voice_count += 1
                self._recent_commentaries.appendleft(
                    {
                        "at": round(now, 3),
                        "game_title": effective_game,
                        "channel": "voice_companion",
                        "text": f"[已转发至语音伴随口播 · turn {tid}]",
                    }
                )
                await self._send_frame(
                    peer,
                    {"type": "commentary.result", "turn_id": tid, "status": "routed_voice"},
                )
                return
            if outcome == "busy":
                await self._send_frame(
                    peer,
                    {
                        "type": "commentary.result",
                        "turn_id": tid,
                        "status": "skipped",
                        "reason": "voice_busy",
                    },
                )
                return

        async with peer.commentary_lock:
            if peer.active_commentary_task is not None and not peer.active_commentary_task.done():
                await self._send_frame(
                    peer,
                    {
                        "type": "commentary.result",
                        "turn_id": tid,
                        "status": "skipped",
                        "reason": "busy",
                    },
                )
                return
            self._last_commentary_at = now
            cancel_event = asyncio.Event()
            task = asyncio.create_task(
                self._run_standalone_commentary(
                    peer,
                    tid=tid,
                    frames=query_frames,
                    game_title=effective_game,
                    window_title=self._window_title,
                    change_score=change_score,
                    cancel_event=cancel_event,
                )
            )
            task.add_done_callback(self._consume_task_exception)
            peer.active_commentary_task = task
            peer.active_commentary_cancel = cancel_event

    def _reset_watch_state(self) -> None:
        self._paused = False
        self._game_title = ""
        self._window_title = ""
        self.clear_frames()

    def _on_peer_attached(self, peer: _ScreenPeer) -> None:
        self._reset_watch_state()

    async def _on_peer_disconnecting(self, peer: _ScreenPeer) -> None:
        await self._cancel_active_commentary(peer)

    def _on_peer_detached(self, peer: _ScreenPeer) -> None:
        self._reset_watch_state()

    async def _reject_frame_push(
        self, peer: _ScreenPeer, *, reason: str, tid: str, want_commentary: bool
    ) -> None:
        self.clear_frames()
        await self._send_frame(
            peer,
            {"type": "frame.ack", "accepted": 0, "buffered": 0, "reason": reason},
        )
        if want_commentary:
            await self._send_frame(
                peer,
                {
                    "type": "commentary.result",
                    "turn_id": tid,
                    "status": "skipped",
                    "reason": reason,
                },
            )

    async def _handle_frame(self, peer: _ScreenPeer, typ: str, frame: dict[str, Any]) -> None:
        if typ == "watch.start":
            await self._cancel_active_commentary(peer)
            now = self.clock()
            self._paused = False
            self._game_title = sanitize_sensor_text(
                str(frame.get("game_title") or ""), self.s, max_tokens=16
            )
            self._window_title = sanitize_sensor_text(
                str(frame.get("window_title") or ""), self.s, max_tokens=20
            )
            self._last_commentary_at = max(self._last_commentary_at, now)
            self.clear_frames()
            await self._send_frame(
                peer,
                {
                    "type": "watch.ready",
                    "game_title": self._game_title,
                    "window_title": self._window_title,
                    "paused": False,
                    "config": self.config.model_dump(),
                },
            )
        elif typ == "watch.pause":
            self._paused = True
            await self._cancel_active_commentary(peer)
            cleared = self.clear_frames()
            await self._send_frame(peer, {"type": "watch.paused", "cleared": cleared})
        elif typ == "watch.resume":
            self._paused = False
            self._last_commentary_at = max(self._last_commentary_at, self.clock())
            await self._send_frame(peer, {"type": "watch.resumed"})
        elif typ == "watch.stop":
            await self._cancel_active_commentary(peer)
            cleared = self.clear_frames()
            self._paused = False
            self._game_title = ""
            self._window_title = ""
            await self._send_frame(peer, {"type": "watch.stopped", "cleared": cleared})
        elif typ == "frame.push":
            want_commentary = bool(frame.get("request_commentary"))
            tid = normalize_turn_id(frame.get("turn_id"))
            if not self.config.enabled:
                await self._reject_frame_push(
                    peer,
                    reason="screen_watch_disabled",
                    tid=tid,
                    want_commentary=want_commentary,
                )
                return
            if self._paused:
                await self._reject_frame_push(
                    peer,
                    reason="screen_watch_paused",
                    tid=tid,
                    want_commentary=want_commentary,
                )
                return
            now = self.clock()
            self._prune_frames(now)
            try:
                decoded = await decode_b64_frames_async(
                    frame.get("frames"), 2, self.s, error_prefix="screen"
                )
            except Rejected as exc:
                await self._send_frame(
                    peer,
                    {
                        "type": "frame.ack",
                        "accepted": 0,
                        "buffered": len(self._frames),
                        "reason": str(exc),
                    },
                )
                return
            if not decoded:
                await self._send_frame(
                    peer,
                    {
                        "type": "frame.ack",
                        "accepted": 0,
                        "buffered": len(self._frames),
                        "reason": "empty_frames",
                    },
                )
                return

            if "game_title" in frame:
                self._game_title = sanitize_sensor_text(
                    str(frame.get("game_title") or ""), self.s, max_tokens=16
                )
            if "window_title" in frame:
                self._window_title = sanitize_sensor_text(
                    str(frame.get("window_title") or ""), self.s, max_tokens=20
                )
            raw_score = frame.get("change_score", 0.0)
            change_score = (
                float(raw_score)
                if isinstance(raw_score, (int, float))
                and not isinstance(raw_score, bool)
                and math.isfinite(float(raw_score))
                else 0.0
            )
            change_score = max(0.0, min(1.0, round(change_score, 4)))
            raw_cap = frame.get("captured_at", now)
            captured_at = (
                float(raw_cap)
                if isinstance(raw_cap, (int, float))
                and not isinstance(raw_cap, bool)
                and math.isfinite(float(raw_cap))
                else now
            )
            for img in decoded:
                self._frames.append(
                    _BufferedFrame(
                        captured_at=captured_at,
                        received_at=now,
                        game_title=self._game_title,
                        change_score=change_score,
                        image=img,
                    )
                )
            self._prune_frames(now)
            self.frames_received += len(decoded)
            await self._send_frame(
                peer,
                {
                    "type": "frame.ack",
                    "accepted": len(decoded),
                    "buffered": len(self._frames),
                },
            )
            if want_commentary:
                await self._handle_commentary_request(
                    peer, tid=tid, change_score=change_score, now=now
                )
        else:
            await super()._handle_frame(peer, typ, frame)
