"""Unit and regression tests for shared Owner realtime reverse-WS base (owner_ws_base.py)."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from hakimi.config import OwnerBinding
from hakimi.owner_ws_base import (
    OwnerWsBase,
    OwnerWsPeer,
    cancel_task_with_timeout,
    clean_spoken_text,
    consume_task_exception,
    decode_b64_frames,
    decode_b64_frames_async,
    decode_ws_json_frame,
    normalize_turn_id,
    rejected_reason,
    strip_markdown_noise,
)
from hakimi.screen_watch import (
    ScreenWatch,
    _ScreenPeer,
)
from hakimi.screen_watch import (
    decode_ws_json_frame as sw_decode_ws_json_frame,
)
from hakimi.screen_watch import (
    strip_markdown_noise as sw_strip_markdown_noise,
)
from hakimi.security import Rejected
from hakimi.store import Store
from hakimi.voice_companion import VoiceCompanion, _CompanionPeer
from tests.test_delivery_resilience import TINY_PNG_B64
from tests.test_screen_watch import _screen_settings
from tests.test_voice_companion import _companion_settings, _SocketDouble


class _DummyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = True
    label: str = "default"


class _DummyHub(OwnerWsBase[_DummyConfig, OwnerWsPeer]):
    _config_model = _DummyConfig
    _peer_cls = OwnerWsPeer
    _config_key = "dummy_ws_config"
    _vault_ctx_cfg = "admin:dummy_ws_config"
    _schema_ddl = None
    _filter_config_fields = True
    _ws_error_prefix = "dummy"
    _owner_event_prefix = "dm"
    _owner_subject_prefix = "dummy"
    _bg_task_error_event = "dummy_ws_bg_task_error"
    _connected_metric = "dummy_connected"
    _disconnected_metric = "dummy_disconnected"
    _ws_enabled_attr = "companion_ws_enabled"
    _ws_token_attr = "companion_ws_token"
    _ws_max_frame_bytes_attr = "companion_ws_max_frame_bytes"

    def __init__(self, settings: Any, store: Any, service: Any, *, clock=None) -> None:
        kwargs = {"clock": clock} if clock is not None else {}
        super().__init__(settings, store, service, **kwargs)
        self.events: list[tuple[str, Any]] = []
        self.retired_reasons: list[tuple[str, str]] = []

    def _on_peer_attached(self, peer: OwnerWsPeer) -> None:
        self.events.append(("attached", peer.client_id))

    async def _on_retire_peer(self, peer: OwnerWsPeer, *, reason: str) -> None:
        self.retired_reasons.append((peer.client_id, reason))

    async def _on_peer_disconnecting(self, peer: OwnerWsPeer) -> None:
        self.events.append(("disconnecting", peer.client_id))

    def _on_peer_detached(self, peer: OwnerWsPeer) -> None:
        self.events.append(("detached", peer.client_id))

    async def _handle_frame(self, peer: OwnerWsPeer, typ: str, frame: dict[str, Any]) -> None:
        if typ == "echo":
            await self._send_frame(peer, {"type": "echo.ok", "v": frame.get("v")})
            return
        await super()._handle_frame(peer, typ, frame)


def test_inheritance_and_shared_reexports():
    assert issubclass(VoiceCompanion, OwnerWsBase)
    assert issubclass(ScreenWatch, OwnerWsBase)
    assert issubclass(_CompanionPeer, OwnerWsPeer)
    assert issubclass(_ScreenPeer, OwnerWsPeer)
    assert sw_decode_ws_json_frame is decode_ws_json_frame
    assert sw_strip_markdown_noise is strip_markdown_noise


def test_text_turn_id_and_rejected_helpers():
    assert strip_markdown_noise("## **标题**\n- `条目` __加粗__") == "标题\n条目 加粗"
    assert clean_spoken_text("  **你好**   `世界`  ", ["top-secret"], limit=20) == "你好 世界"
    with pytest.raises(Rejected, match="invalid_output"):
        clean_spoken_text("口令 top-secret 在这", ["top-secret"])

    assert normalize_turn_id(" turn_1.a-b ") == "turn_1.a-b"
    minted = normalize_turn_id("bad id!", fallback_prefix="sw-")
    assert minted.startswith("sw-") and len(minted) == 15
    assert len(normalize_turn_id(None)) == 12

    assert rejected_reason(Rejected("budget_exceeded"), "fallback") == "budget_exceeded"
    assert rejected_reason(Rejected("Bad Reason With Spaces!"), "fallback") == "fallback"


def test_decode_ws_json_frame_strict_validation():
    assert decode_ws_json_frame('{"type":"ping"}', 1024, error_prefix="dummy") == {"type": "ping"}
    assert decode_ws_json_frame(b'{"type":"ping"}', 1024, error_prefix="dummy") == {"type": "ping"}

    with pytest.raises(Rejected, match="dummy_frame_too_large"):
        decode_ws_json_frame('{"a":"1234567890"}', 8, error_prefix="dummy")

    for bad in (
        '{"a":1,"a":2}',
        '{"x":NaN}',
        '{"x":Infinity}',
        '["not", "dict"]',
        b"\xff\xfe",
        "{broken",
    ):
        with pytest.raises(Rejected, match="dummy_invalid_json"):
            decode_ws_json_frame(bad, 1024, error_prefix="dummy")


async def test_decode_b64_frames_sync_and_async(settings):
    raw_png_b64 = TINY_PNG_B64.removeprefix("base64://")
    imgs = decode_b64_frames(
        [
            {"data": f"data:image/png;base64,{raw_png_b64}"},
            f"base64://{raw_png_b64}",
        ],
        2,
        settings,
        error_prefix="dummy",
    )
    assert len(imgs) == 2

    # max_frames=1 caps output to 1 frame even when 2 provided
    imgs_one = decode_b64_frames([TINY_PNG_B64, TINY_PNG_B64], 1, settings, error_prefix="dummy")
    assert len(imgs_one) == 1

    with pytest.raises(Rejected, match="dummy_invalid_frames"):
        decode_b64_frames("not-a-list", 2, settings, error_prefix="dummy")
    with pytest.raises(Rejected, match="dummy_too_many_frames"):
        decode_b64_frames(
            [TINY_PNG_B64, TINY_PNG_B64, TINY_PNG_B64], 2, settings, error_prefix="dummy"
        )
    with pytest.raises(Rejected, match="dummy_invalid_frames"):
        decode_b64_frames(["%%%not-base64%%%"], 2, settings, error_prefix="dummy")
    with pytest.raises(Rejected, match="dummy_frame_too_large"):
        tiny_limit_s = settings.model_copy(update={"image_max_bytes": 4})
        decode_b64_frames([TINY_PNG_B64], 2, tiny_limit_s, error_prefix="dummy")

    assert await decode_b64_frames_async([], 2, settings) == []
    seen_custom: list[str] = []

    def _custom_decoder(raw_frames, max_frames, s, *, error_prefix="screen"):
        seen_custom.append(error_prefix)
        return decode_b64_frames(raw_frames, max_frames, s, error_prefix=error_prefix)

    async_imgs = await decode_b64_frames_async(
        [TINY_PNG_B64], 2, settings, error_prefix="custom", _decoder=_custom_decoder
    )
    assert len(async_imgs) == 1 and seen_custom == ["custom"]


async def test_task_exception_and_cancel_helpers(caplog):
    async def _boom():
        raise RuntimeError("boom")

    t_err = asyncio.create_task(_boom())
    with pytest.raises(RuntimeError):
        await t_err
    with caplog.at_level(logging.DEBUG, logger="hakimi"):
        consume_task_exception(t_err, event_name="test_bg_err")
    assert any(
        "test_bg_err" in rec.message and "RuntimeError" in rec.message for rec in caplog.records
    )

    # Cancelled task is silently ignored
    t_can = asyncio.create_task(asyncio.sleep(10))
    t_can.cancel()
    await asyncio.gather(t_can, return_exceptions=True)
    consume_task_exception(t_can, event_name="should_not_log")

    # cancel_task_with_timeout sets event and cancels task cleanly
    ev = asyncio.Event()
    started = asyncio.Event()

    async def _waiter():
        started.set()
        await asyncio.sleep(10)

    t_wait = asyncio.create_task(_waiter())
    await started.wait()
    await cancel_task_with_timeout(t_wait, ev, wait_seconds=1.0)
    assert ev.is_set() and t_wait.done()

    # Stubborn task ignoring CancelledError times out cleanly without raising
    ev2 = asyncio.Event()
    started2 = asyncio.Event()

    async def _stubborn():
        started2.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)

    t_stub = asyncio.create_task(_stubborn())
    await started2.wait()
    await cancel_task_with_timeout(t_stub, ev2, wait_seconds=0.02)
    assert ev2.is_set()
    await asyncio.gather(t_stub, return_exceptions=True)


async def test_owner_identity_resolution_and_context_plumbing(settings):
    store = Store(settings)
    await store.open()
    try:
        # 1. Pure telegram preferred binding (ignores legacy "qq" entry)
        tg_s = _companion_settings(
            settings,
            onebot_enabled=False,
            owner_qq_id="",
            owner_delivery_platform="telegram",
            social_owner_bindings={
                "qq": OwnerBinding(bot_id="legacy", user_id="legacy-u"),
                "telegram": OwnerBinding(bot_id="tg-bot-1", user_id="tg-owner-9"),
            },
        )
        recall_calls: list[tuple[Any, str, str]] = []

        class _FakeHub:
            async def recall_context(self, msg, query, *, mode, now):
                recall_calls.append((msg, query, mode))
                return {"owner_notebook_snapshot": "readonly-note"}

        fake_svc = SimpleNamespace(
            secrets=["svc-secret-1"],
            memory_hub=_FakeHub(),
            world_state=SimpleNamespace(current=SimpleNamespace(mood="happy", energy=91)),
        )
        hub = _DummyHub(tg_s, store, fake_svc, clock=lambda: 1000.0)
        assert hub._resolve_owner_identity() == ("telegram", "tg-bot-1", "tg-owner-9")
        assert hub._owner_subject("telegram", "tg-owner-9") == "dummy:owner:telegram:tg-owner-9"
        assert hub._owner_subject("onebot", "20000") == "dummy:owner:20000"
        assert hub._active_secrets() == ["svc-secret-1"]

        msg = hub._build_owner_message("telegram", "tg-bot-1", "tg-owner-9", text="hi", now=1000.0)
        assert msg.kind == "private" and msg.conversation_id == "tg-owner-9"
        assert msg.event_id.startswith("dm-")

        ctx = await hub._recall_owner_context(
            msg, "query", mode="voice", now=1000.0, include_world_state=True
        )
        assert ctx == {
            "owner_notebook_snapshot": "readonly-note",
            "world_state": {"mood": "happy", "energy": 91},
        }
        assert recall_calls and recall_calls[0][2] == "voice"

        # 2. No owner configured returns None (never grants owner scope)
        no_owner_s = _companion_settings(
            settings,
            onebot_enabled=False,
            owner_qq_id="",
            social_owner_bindings={"qq": OwnerBinding(bot_id="legacy", user_id="legacy-u")},
        )
        hub_none = _DummyHub(no_owner_s, store, SimpleNamespace(), clock=lambda: 1000.0)
        assert hub_none._resolve_owner_identity() is None
    finally:
        await store.close()


async def test_base_config_lifecycle_superseding_and_error_guards(settings):
    now = [2000.0]
    s = _companion_settings(settings)
    store = Store(s)
    await store.open()
    metrics: list[str] = []
    svc = SimpleNamespace(record=metrics.append)
    try:
        hub = _DummyHub(s, store, svc, clock=lambda: now[0])

        # Pre-seed stored config containing an extra legacy field -> filtered cleanly
        sealed = store.vault.seal(
            _DummyHub._vault_ctx_cfg, {"enabled": False, "label": "from-db", "legacy_field": 123}
        )
        async with store.transaction():
            await store.db.execute(
                "INSERT OR REPLACE INTO admin_config VALUES (?,?)",
                (_DummyHub._config_key, sealed),
            )

        await asyncio.gather(hub.initialize(), hub.initialize())
        assert hub.initialized and hub.overridden is True
        assert hub.config.enabled is False and hub.config.label == "from-db"

        # Serve peer 1: ping, custom echo, unknown frame, config.sync
        sock1 = _SocketDouble()
        t1 = asyncio.create_task(
            hub.serve(
                sock1.receive,
                sock1.send,
                sock1.close,
                source_ip="10.0.0.1",
                adapter_id="adp1",
                client_id="c1",
            )
        )
        await sock1.push({"type": "ping"})
        pong = (await sock1.recv_until(lambda m: m["type"] == "pong"))[-1]
        assert pong["ts"] == 2000.0

        await sock1.push({"type": "echo", "v": 42})
        echo = (await sock1.recv_until(lambda m: m["type"] == "echo.ok"))[-1]
        assert echo["v"] == 42

        await sock1.push({"type": "nope"})
        err = (await sock1.recv_until(lambda m: m["type"] == "error"))[-1]
        assert err["reason"] == "dummy_unknown_frame"

        st = await hub.set_config(_DummyConfig(enabled=True, label="live"))
        assert st["online"] is True and st["source"] == "sqlite" and st["config"]["label"] == "live"
        synced = (await sock1.recv_until(lambda m: m["type"] == "config.sync"))[-1]
        assert synced["config"] == {"enabled": True, "label": "live"}

        # Supersede peer 1 with peer 2 -> peer 1 retired cleanly, peer 2 remains active
        sock2 = _SocketDouble()
        t2 = asyncio.create_task(
            hub.serve(
                sock2.receive,
                sock2.send,
                sock2.close,
                source_ip="10.0.0.2",
                adapter_id="adp2",
                client_id="c2",
            )
        )
        await sock2.push({"type": "ping"})
        await sock2.recv_until(lambda m: m["type"] == "pong")
        await asyncio.wait_for(asyncio.gather(t1, return_exceptions=True), 2.0)

        assert ("c1", "superseded") in hub.retired_reasons
        assert 1012 in sock1.closed_codes
        assert hub.status_summary()["online"] is True
        assert hub.status_summary()["client_id"] == "c2"

        # Invalid JSON frame sends error and disconnects peer 2 cleanly
        await sock2.incoming.put("{not valid json")
        bad_err = (await sock2.recv_until(lambda m: m["type"] == "error"))[-1]
        assert bad_err["reason"] == "dummy_invalid_json"
        await asyncio.wait_for(t2, 2.0)
        assert hub.status_summary()["online"] is False

        # Reset config deletes SQLite override
        reset_st = await hub.set_config(None)
        assert reset_st["source"] == "default" and reset_st["config"]["label"] == "default"
        assert metrics.count("dummy_connected") == 2
        assert metrics.count("dummy_disconnected") == 2

        # Corrupt vault payload falls back safely to defaults on fresh initialize
        async with store.transaction():
            await store.db.execute(
                "INSERT OR REPLACE INTO admin_config VALUES (?,?)",
                (_DummyHub._config_key, b"corrupt-ciphertext"),
            )
        hub2 = _DummyHub(s, store, svc, clock=lambda: now[0])
        await hub2.initialize()
        assert hub2.overridden is False and hub2.config.label == "default"

        await hub.close()
    finally:
        await store.close()


async def test_screen_watch_and_voice_companion_peer_superseding_regression(settings):
    now = [3000.0]
    s = _companion_settings(_screen_settings(settings))
    store = Store(s)
    await store.open()
    svc = SimpleNamespace(record=lambda _ev: None, secrets=[])
    try:
        # 1. ScreenWatch superseding must NOT wipe new peer's freshly pushed frames
        sw = ScreenWatch(s, store, svc, clock=lambda: now[0])
        sw_sock1 = _SocketDouble()
        sw_t1 = asyncio.create_task(
            sw.serve(
                sw_sock1.receive,
                sw_sock1.send,
                sw_sock1.close,
                source_ip="127.0.0.1",
                adapter_id="cap",
                client_id="sw-old",
            )
        )
        await sw_sock1.push({"type": "watch.start", "game_title": "旧游戏"})
        await sw_sock1.recv_until(lambda m: m["type"] == "watch.ready")
        await sw_sock1.push({"type": "frame.push", "frames": [TINY_PNG_B64]})
        await sw_sock1.recv_until(lambda m: m["type"] == "frame.ack")

        sw_sock2 = _SocketDouble()
        sw_t2 = asyncio.create_task(
            sw.serve(
                sw_sock2.receive,
                sw_sock2.send,
                sw_sock2.close,
                source_ip="127.0.0.1",
                adapter_id="cap",
                client_id="sw-new",
            )
        )
        await sw_sock2.push({"type": "watch.start", "game_title": "新游戏"})
        await sw_sock2.recv_until(lambda m: m["type"] == "watch.ready")
        await sw_sock2.push({"type": "frame.push", "frames": [TINY_PNG_B64]})
        await sw_sock2.recv_until(lambda m: m["type"] == "frame.ack")
        await asyncio.wait_for(asyncio.gather(sw_t1, return_exceptions=True), 2.0)

        imgs, game = sw.latest_frames(owner_only=True, now=now[0])
        assert len(imgs) == 1 and game == "新游戏"
        assert sw.status_summary()["client_id"] == "sw-new"
        await sw.close()
        await asyncio.wait_for(asyncio.gather(sw_t2, return_exceptions=True), 2.0)
        assert sw.latest_frames(owner_only=True, now=now[0]) == ([], "")

        # 2. VoiceCompanion superseding finalizes old session with status="superseded"
        vc = VoiceCompanion(s, store, svc, clock=lambda: now[0])
        vc_sock1 = _SocketDouble()
        vc_t1 = asyncio.create_task(
            vc.serve(
                vc_sock1.receive,
                vc_sock1.send,
                vc_sock1.close,
                source_ip="127.0.0.1",
                adapter_id="desktop",
                client_id="vc-old",
            )
        )
        await vc_sock1.push({"type": "session.start", "mode": "owner_private", "game_title": "MC"})
        ready1 = (await vc_sock1.recv_until(lambda m: m["type"] == "session.ready"))[-1]
        old_sid = ready1["session_id"]

        vc_sock2 = _SocketDouble()
        vc_t2 = asyncio.create_task(
            vc.serve(
                vc_sock2.receive,
                vc_sock2.send,
                vc_sock2.close,
                source_ip="127.0.0.1",
                adapter_id="desktop",
                client_id="vc-new",
            )
        )
        await vc_sock2.push({"type": "ping"})
        await vc_sock2.recv_until(lambda m: m["type"] == "pong")
        await asyncio.wait_for(asyncio.gather(vc_t1, return_exceptions=True), 2.0)

        row = await store.one("SELECT status FROM voice_companion_sessions WHERE id=?", (old_sid,))
        assert row and row[0] == "superseded"
        assert vc.status_summary()["online"] is True
        assert vc.status_summary()["client_id"] == "vc-new"
        await vc.close()
        await asyncio.wait_for(asyncio.gather(vc_t2, return_exceptions=True), 2.0)
        assert vc.status_summary()["online"] is False
        assert json.loads(json.dumps(await vc.admin_status()))["online"] is False
    finally:
        await store.close()
