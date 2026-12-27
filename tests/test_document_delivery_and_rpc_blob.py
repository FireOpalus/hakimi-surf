"""Unit and E2E tests for generic document delivery (QQ/TG), WEBP->PNG, and PluginBus blob RPC."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.models import Message
from hakimi.modules.actions import ActionCall, NoArgs
from hakimi.modules.adapters import Sender
from hakimi.modules.base import BaseModule
from hakimi.modules.onebot_transport import (
    MAX_ONEBOT_DOCUMENT_BYTES,
    WebSocketTransport,
    response_data,
    validate_action,
)
from hakimi.modules.qq_social import QQSocialModule
from hakimi.outgoing import (
    platform_supports_document,
    send_platform_document,
    send_platform_image,
)
from hakimi.plugin_bus import PluginBus
from hakimi.security import Rejected
from hakimi.social import OwnerBinding
from hakimi_plugin_sdk import (
    ActionSpec,
    BlobResult,
    HakimiPluginClient,
    PluginRuntimeConfig,
)
from plugins.telegram import TelegramBotApi, TelegramPlugin
from tests.fakes import FakeGateway
from tests.test_admin import TOKEN
from tests.test_plugin_telegram import _LoopbackBridge, _wait_until

TG_BOT_TOKEN = "99887766:AAFakeSecretTelegramTokenForDocTests"
TG_BOT_ID = "99887766"
TG_OWNER_UID = "555000111"
TG_GROUP_ID = "-1001234567890"


def _make_image_bytes(fmt: str = "PNG", color: tuple[int, int, int] = (40, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=color).save(buf, format=fmt)
    return buf.getvalue()


def _make_onebot_msg(
    *,
    kind: str = "private",
    user_id: str = "20000",
    conversation_id: str | None = None,
    created_at: float | None = None,
) -> Message:
    conv = conversation_id if conversation_id is not None else user_id
    return Message(
        platform="onebot",
        bot_id="10000",
        event_id="9001",
        user_id=user_id,
        kind=kind,  # type: ignore[arg-type]
        conversation_id=conv,
        text="test",
        addressed=True,
        created_at=time.time() if created_at is None else created_at,
    )


def _make_tg_msg(
    *,
    kind: str = "private",
    user_id: str = TG_OWNER_UID,
    conversation_id: str | None = None,
    created_at: float | None = None,
) -> Message:
    conv = conversation_id if conversation_id is not None else user_id
    return Message(
        platform="telegram",
        bot_id=TG_BOT_ID,
        event_id="7001",
        user_id=user_id,
        kind=kind,  # type: ignore[arg-type]
        conversation_id=conv,
        text="test",
        addressed=True,
        created_at=time.time() if created_at is None else created_at,
    )


def _get_bus(svc: Any) -> PluginBus:
    bus = getattr(svc, "plugin_bus", None)
    return bus if bus is not None else svc.modules.systems["plugin_bus"].plugin_bus


# ---------------------------------------------------------------------------
# 1. BaseModule defaults & QQ / OneBot transport + Sender document/WEBP tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_base_module_document_and_attachment_defaults() -> None:
    class _DummyModule(BaseModule):
        module_id = "dummy"

        async def _raw_sensor_summary(self) -> str:
            return "ok"

    mod = _DummyModule()
    assert mod.supports_document is False
    assert mod.accepts_turn_attachments is False
    with pytest.raises(NotImplementedError):
        await mod.send_document(_make_onebot_msg(), b"hello", filename="a.txt")


def test_onebot_validate_and_response_data_for_document_uploads(settings: Any) -> None:
    s = settings.model_copy(
        update={
            "owner_qq_id": "20000",
            "onebot_self_id": "10000",
            "onebot_allowed_groups": {"30001"},
            "onebot_allowed_users": {"20001"},
            "onebot_private_mode": "owner_and_allowlist",
            "group_policies": {"onebot:30001": "at_only"},
        }
    )
    b64_uri = "base64://" + base64.b64encode(b"%PDF-1.7 sample").decode("ascii")

    validate_action(s, "upload_private_file", {"user_id": 20000, "file": b64_uri, "name": "a.pdf"})
    validate_action(s, "upload_private_file", {"user_id": 20001, "file": b64_uri, "name": "a.md"})
    validate_action(
        s,
        "upload_group_file",
        {"group_id": 30001, "file": b64_uri, "name": "report.csv", "folder": ""},
    )

    # NapCat frequently returns data: null on successful upload.
    assert response_data({"status": "ok", "retcode": 0, "data": None}, "upload_private_file") == {}
    assert response_data({"status": "ok", "retcode": 0, "data": None}, "upload_group_file") == {}

    # Reject local paths, URLs, traversal names, dotfiles, unauthorized targets, muted groups.
    bad_cases: list[tuple[str, dict[str, Any]]] = [
        ("upload_private_file", {"user_id": 20000, "file": "/etc/passwd", "name": "a.txt"}),
        ("upload_private_file", {"user_id": 20000, "file": "file:///etc/passwd", "name": "a.txt"}),
        (
            "upload_private_file",
            {"user_id": 20000, "file": "https://example.com/a.pdf", "name": "a.pdf"},
        ),
        ("upload_private_file", {"user_id": 20000, "file": b64_uri, "name": "../a.pdf"}),
        ("upload_private_file", {"user_id": 20000, "file": b64_uri, "name": ".env"}),
        ("upload_private_file", {"user_id": 99999, "file": b64_uri, "name": "a.pdf"}),
        ("upload_group_file", {"group_id": 99999, "file": b64_uri, "name": "a.pdf"}),
        (
            "upload_private_file",
            {
                "user_id": 20000,
                "file": "base64://" + "A" * (((MAX_ONEBOT_DOCUMENT_BYTES + 10) * 4) // 3 + 16),
                "name": "big.pdf",
            },
        ),
    ]
    for action, params in bad_cases:
        with pytest.raises(Rejected, match="onebot_action_forbidden"):
            validate_action(s, action, params)

    muted_s = s.model_copy(update={"group_policies": {"onebot:30001": "muted"}})
    with pytest.raises(Rejected, match="onebot_action_forbidden"):
        validate_action(
            muted_s,
            "upload_group_file",
            {"group_id": 30001, "file": b64_uri, "name": "a.pdf"},
        )


@pytest.mark.asyncio
async def test_onebot_ws_document_upload_uncertain_on_post_dispatch_timeout(settings: Any) -> None:
    s = settings.model_copy(
        update={
            "owner_qq_id": "20000",
            "onebot_self_id": "10000",
            "ws_rpc_timeout": 1.0,
        }
    )
    ws = WebSocketTransport(s)
    sent_frames: list[dict[str, Any]] = []
    server_in: asyncio.Queue[str] = asyncio.Queue()

    async def recv() -> str:
        return await server_in.get()

    async def send(raw: str) -> None:
        frame = json.loads(raw)
        sent_frames.append(frame)
        if frame.get("action") == "get_login_info":
            await server_in.put(
                json.dumps(
                    {
                        "status": "ok",
                        "retcode": 0,
                        "data": {"user_id": 10000},
                        "echo": frame["echo"],
                    }
                )
            )
        elif frame.get("action") == "upload_private_file":
            # Simulate dropped transport after frame dispatch.
            raise OSError("connection reset after send")

    async def close(_code: int = 1000) -> None:
        return None

    serve_task = asyncio.create_task(
        ws.serve(recv, send, close, lambda _ev: asyncio.sleep(0, result="ok"))
    )
    try:
        await asyncio.wait_for(ws.ready.wait(), timeout=2.0)
        b64_uri = "base64://" + base64.b64encode(b"hello world").decode("ascii")
        with pytest.raises(Rejected, match="onebot_delivery_uncertain"):
            await ws.call(
                "upload_private_file",
                {"user_id": 20000, "file": b64_uri, "name": "notes.md"},
            )
    finally:
        serve_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await serve_task


@pytest.mark.asyncio
async def test_qq_sender_document_delivery_and_webp_conversion(settings: Any) -> None:
    s = settings.model_copy(
        update={
            "onebot_enabled": True,
            "onebot_self_id": "10000",
            "owner_qq_id": "20000",
            "onebot_allowed_groups": {"30001"},
            "group_policies": {"onebot:30001": "at_only"},
            "send_delay_min": 0.0,
            "send_delay_max": 0.0,
        }
    )

    calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeOneBot:
        async def call(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
            validate_action(s, action, params)
            calls.append((action, params))
            if action == "upload_private_file":
                # NapCat null-data success shape -> normalized to {}
                return response_data({"status": "ok", "retcode": 0, "data": None}, action)
            if action == "upload_group_file":
                return {"file_id": None}
            return {"message_id": 424242}

    async with httpx.AsyncClient() as http:
        sender = Sender(s, http, _FakeOneBot())  # type: ignore[arg-type]
        qq_mod = QQSocialModule(
            s, service=SimpleNamespace(sender=sender, s=s), connected=lambda: True
        )
        svc = SimpleNamespace(s=s, sender=sender)

        assert qq_mod.supports_document is True
        dm_msg = _make_onebot_msg(kind="private", user_id="20000", created_at=1_700_000_000.0)
        grp_msg = _make_onebot_msg(kind="group", user_id="20000", conversation_id="30001")
        assert platform_supports_document(svc, dm_msg) is True

        # 1) Proactive DM PDF upload succeeds even with synthetic timestamp & null NapCat response.
        res_dm = await send_platform_document(
            svc,
            dm_msg,
            b"%PDF-1.7 report",
            filename="summary.pdf",
            mime_type="application/pdf",
            proactive=True,
        )
        assert res_dm["message_id"].startswith("onebot_file_")
        assert calls[-1][0] == "upload_private_file"
        assert calls[-1][1]["user_id"] == 20000
        assert calls[-1][1]["name"] == "summary.pdf"
        assert calls[-1][1]["file"].startswith("base64://")

        # 2) Group MD upload via QQSocialModule.send_document
        doc_id = await qq_mod.send_document(
            grp_msg,
            b"# Title\nBody",
            filename="brief.md",
            mime_type="text/markdown",
        )
        assert doc_id.startswith("onebot_file_")
        assert calls[-1][0] == "upload_group_file"
        assert calls[-1][1]["group_id"] == 30001
        assert calls[-1][1]["name"] == "brief.md"

        # 3) Security rejections: disallowed extension, oversized (> 8 MiB), official qq platform.
        with pytest.raises(Rejected, match="invalid_document_filename"):
            await send_platform_document(svc, grp_msg, b"SECRET=1", filename=".env")
        with pytest.raises(Rejected, match="invalid_document_filename"):
            await send_platform_document(svc, grp_msg, b"#!/bin/sh", filename="run.sh")
        with pytest.raises(Rejected, match="document_payload_too_large"):
            await send_platform_document(
                svc, grp_msg, b"x" * (MAX_ONEBOT_DOCUMENT_BYTES + 1), filename="huge.pdf"
            )
        qq_official_msg = dm_msg.model_copy(update={"platform": "qq"})
        assert platform_supports_document(svc, qq_official_msg) is False
        with pytest.raises(Rejected, match="document_delivery_forbidden"):
            await send_platform_document(svc, qq_official_msg, b"hi", filename="a.txt")

        # 4) WEBP image sent to OneBot is transparently converted to PNG via Pillow!
        webp_bytes = _make_image_bytes("WEBP", color=(10, 200, 120))
        assert webp_bytes[:4] == b"RIFF" and webp_bytes[8:12] == b"WEBP"
        img_receipt = await send_platform_image(
            svc,
            dm_msg,
            webp_bytes,
            mime_type="image/webp",
            filename="chart.webp",
            proactive=True,
        )
        assert img_receipt["message_id"] == 424242
        assert calls[-1][0] == "send_private_msg"
        sent_uri = calls[-1][1]["message"][0]["data"]["file"]
        assert sent_uri.startswith("base64://")
        decoded_sent = base64.b64decode(sent_uri[9:])
        assert decoded_sent.startswith(b"\x89PNG\r\n\x1a\n")

        # 5) Corrupt WEBP bytes fail cleanly with invalid_meme_image.
        with pytest.raises(Rejected, match="invalid_meme_image"):
            await send_platform_image(
                svc,
                dm_msg,
                b"RIFF\x00\x00\x00\x00WEBPcorruptdata",
                mime_type="image/webp",
                filename="bad.webp",
                proactive=True,
            )


# ---------------------------------------------------------------------------
# 2. PluginBus.invoke_rpc_blob + staged_attachments forwarding + capabilities
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plugin_bus_invoke_rpc_blob_and_staged_attachments_e2e(settings: Any) -> None:
    s = settings.model_copy(
        update={
            "admin_token": SecretStr(TOKEN),
            "owner_qq_id": "20000",
            "plugin_bus_ws_enabled": True,
        }
    )
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)
    async with app.router.lifespan_context(app):
        svc = app.state.service
        bus = _get_bus(svc)
        token_worker, _ = await bus.create_plugin("worker_x", "Worker X", ["actions", "sensors"])
        token_plain, _ = await bus.create_plugin("plain_y", "Plain Y", ["actions"])

        staged_received: list[dict[str, Any]] = []
        action_received: list[dict[str, Any]] = []
        large_artifact = (b"PDF-CHUNK-DATA-" * 25_000) + b"END"  # ~375 KiB -> chunked transfer
        large_upload = (b"USER-UPLOAD-BYTES-" * 20_000) + b"FIN"  # ~360 KiB -> chunked upload

        async def _handle_stage(params: dict[str, Any]) -> dict[str, Any]:
            blob = params.get("blob")
            meta = params.get("blob_meta") or {}
            staged_received.append(
                {"params": {k: v for k, v in params.items() if k != "blob"}, "blob": blob}
            )
            return {
                "ok": True,
                "batch_id": params["batch_id"],
                "filename": meta.get("filename") or params.get("filename"),
                "byte_size": len(blob or b""),
            }

        async def _handle_fetch(params: dict[str, Any]) -> BlobResult:
            aid = params["artifact_id"]
            payload_bytes = b"small-inline-md" if aid == "small" else large_artifact
            return BlobResult(
                data={
                    "artifact_id": aid,
                    "filename": "note.md" if aid == "small" else "bundle.zip",
                    "secret_leak_test": TOKEN,
                },
                blob=payload_bytes,
                mime_type="text/markdown" if aid == "small" else "application/zip",
                filename="note.md" if aid == "small" else "bundle.zip",
            )

        async def _handle_run(params: dict[str, Any]) -> dict[str, Any]:
            action_received.append(dict(params))
            return {"status": "done", "reason": "ok", "details": {"ok": True}}

        bridge_x = _LoopbackBridge(bus, "worker_x")
        client_x = HakimiPluginClient(
            PluginRuntimeConfig(
                ws_url="ws://loopback/ws/plugin",
                plugin_id="worker_x",
                token=token_worker,
                display_name="Worker X",
                scopes=("actions", "sensors"),
                capabilities=("accepts_turn_attachments",),
            ),
            actions=[
                ActionSpec(
                    name="worker_x.run",
                    description="Run generic task",
                    arguments={},
                    origins=["owner_chat", "admin"],
                    handler=_handle_run,
                )
            ],
            connect_factory=bridge_x.connect_factory,
        )
        client_x.register_rpc("attachments.stage", _handle_stage)
        client_x.register_rpc("worker_x.artifacts.fetch", _handle_fetch)

        bridge_y = _LoopbackBridge(bus, "plain_y")
        client_y = HakimiPluginClient(
            PluginRuntimeConfig(
                ws_url="ws://loopback/ws/plugin",
                plugin_id="plain_y",
                token=token_plain,
                display_name="Plain Y",
                scopes=("actions",),
                capabilities=(),
            ),
            connect_factory=bridge_y.connect_factory,
        )
        client_y.register_rpc("attachments.stage", _handle_stage)

        await client_x.start()
        await client_y.start()
        try:
            assert await client_x.wait_connected(timeout=3.0)
            assert await client_y.wait_connected(timeout=3.0)

            proxy_x = svc.modules.get("worker_x")
            proxy_y = svc.modules.get("plain_y")
            assert proxy_x is not None and proxy_x.accepts_turn_attachments is True
            assert proxy_x.admin_status()["accepts_turn_attachments"] is True
            assert proxy_x.admin_status()["supports_document"] is False
            assert proxy_y is not None and proxy_y.accepts_turn_attachments is False

            # 1) Bot -> Plugin chunked blob via attachments.stage
            res_stage = await bus.invoke_rpc_blob(
                "worker_x",
                "attachments.stage",
                {"batch_id": "b001", "filename": "data.csv", "kind": "file", "index": 0},
                blob=large_upload,
                blob_mime_type="text/csv",
                blob_filename="data.csv",
                max_request_blob_bytes=10 * 1024 * 1024,
                max_response_blob_bytes=0,
            )
            assert res_stage.data["ok"] is True
            assert res_stage.data["byte_size"] == len(large_upload)
            assert res_stage.blob is None
            assert staged_received[-1]["blob"] == large_upload

            # 2) Plugin -> Bot inline + chunked response blob via prefixed custom RPC + secret scrub
            res_small = await bus.invoke_rpc_blob(
                "worker_x",
                "worker_x.artifacts.fetch",
                {"artifact_id": "small"},
                max_response_blob_bytes=10 * 1024 * 1024,
            )
            assert res_small.blob == b"small-inline-md"
            assert res_small.blob_filename == "note.md"
            assert res_small.data["secret_leak_test"] == "[REDACTED]"

            res_large = await bus.invoke_rpc_blob(
                "worker_x",
                "worker_x.artifacts.fetch",
                {"artifact_id": "large"},
                max_response_blob_bytes=10 * 1024 * 1024,
            )
            assert res_large.blob == large_artifact
            assert res_large.blob_filename == "bundle.zip"
            assert res_large.blob_mime_type == "application/zip"

            # 3) Security checks on invoke_rpc_blob
            with pytest.raises(Rejected, match="plugin_scope_rejected"):
                await bus.invoke_rpc_blob(
                    "plain_y",
                    "attachments.stage",
                    {"batch_id": "b002"},
                    blob=b"hi",
                    max_response_blob_bytes=0,
                )
            with pytest.raises(Rejected, match="plugin_invalid_method"):
                await bus.invoke_rpc_blob("worker_x", "other_plugin.fetch", {})
            with pytest.raises(Rejected, match="plugin_invalid_method"):
                await bus.invoke_rpc_blob("worker_x", "delivery.send_document", {})
            with pytest.raises(Rejected, match="plugin_blob_too_large"):
                await bus.invoke_rpc_blob(
                    "worker_x",
                    "attachments.stage",
                    {"batch_id": "b003"},
                    blob=b"0123456789",
                    max_request_blob_bytes=4,
                    max_response_blob_bytes=0,
                )
            with pytest.raises(Rejected, match="plugin_blob_too_large"):
                await bus.invoke_rpc_blob(
                    "worker_x",
                    "worker_x.artifacts.fetch",
                    {"artifact_id": "large"},
                    max_response_blob_bytes=1024,
                )

            # 4) action.run forwards server-verified staged_attachments & reply_scope at top level
            spec = svc.modules.catalog.actions["worker_x.run"]
            call = ActionCall(
                ticket={
                    "origin": "owner_chat",
                    "target_scope": "",
                    "reply_scope": "owner:20000",
                    "staged_attachments": {
                        "batch_id": "b001",
                        "items": [
                            {
                                "filename": "data.csv",
                                "kind": "file",
                                "mime_type": "text/csv",
                                "byte_size": len(large_upload),
                            }
                        ],
                    },
                },
                args=NoArgs(),
                now=time.time(),
            )
            outcome = await spec.run(call)
            assert outcome.status == "done"
            assert action_received[-1]["reply_scope"] == "owner:20000"
            assert action_received[-1]["arguments"] == {}
            assert action_received[-1]["staged_attachments"] == {
                "batch_id": "b001",
                "items": [
                    {
                        "filename": "data.csv",
                        "kind": "file",
                        "mime_type": "text/csv",
                        "byte_size": len(large_upload),
                    }
                ],
            }
        finally:
            await client_x.stop()
            await client_y.stop()
            for br in (bridge_x, bridge_y):
                if br.server_task is not None and not br.server_task.done():
                    br.server_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await br.server_task


# ---------------------------------------------------------------------------
# 3. Telegram send_document & send_platform_image E2E over PluginBus
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telegram_send_document_and_image_e2e(settings: Any) -> None:
    s = settings.model_copy(
        update={
            "admin_token": SecretStr(TOKEN),
            "owner_qq_id": "20000",
            "plugin_bus_ws_enabled": True,
            "social_owner_bindings": {
                "telegram": OwnerBinding(bot_id=TG_BOT_ID, user_id=TG_OWNER_UID)
            },
            "group_policies": {f"telegram:{TG_GROUP_ID}": "at_only"},
        }
    )

    tg_requests: list[tuple[str, bytes, str]] = []
    fail_first_reply = {"armed": True}

    def _mock_tg_handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"id": int(TG_BOT_ID), "username": "hakimi_test_bot"}},
            )
        body = request.read()
        content_type = request.headers.get("content-type", "")
        tg_requests.append((method, body, content_type))
        if method == "sendDocument" and fail_first_reply["armed"] and b"reply_parameters" in body:
            fail_first_reply["armed"] = False
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: replied message not found",
                },
            )
        return httpx.Response(
            200, json={"ok": True, "result": {"message_id": 8800 + len(tg_requests)}}
        )

    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)
    async with app.router.lifespan_context(app):
        svc = app.state.service
        bus = _get_bus(svc)
        tg_token, _ = await bus.create_plugin(
            "telegram", "Telegram 社交", ["chat", "media", "sensors"]
        )
        bridge = _LoopbackBridge(bus, "telegram")

        async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_tg_handler)) as tg_http:
            api = TelegramBotApi(TG_BOT_TOKEN, http=tg_http)
            plugin = TelegramPlugin(
                ws_url="ws://loopback/ws/plugin",
                token=tg_token,
                bot_token=TG_BOT_TOKEN,
                owner_user_id=TG_OWNER_UID,
                allowed_groups={TG_GROUP_ID},
                api=api,
                connect_factory=bridge.connect_factory,
                enable_polling=False,
            )
            await plugin.client.start()
            try:
                assert await plugin.client.wait_connected(timeout=3.0)
                tg_proxy = svc.modules.get("telegram")
                assert tg_proxy is not None
                # getMe sets the local ID before the host can accept outbound RPCs.
                await _wait_until(
                    lambda: plugin._can_poll() and tg_proxy.chat_connected("telegram"),
                    max_wait=1.5,
                )
                assert plugin.bot_id == tg_proxy.bot_id_for("telegram") == TG_BOT_ID
                assert tg_proxy.supports_document is True
                assert tg_proxy.admin_status()["supports_document"] is True

                dm_msg = _make_tg_msg(
                    kind="private", user_id=TG_OWNER_UID, created_at=1_700_000_000.0
                )
                grp_msg = _make_tg_msg(
                    kind="group", user_id=TG_OWNER_UID, conversation_id=TG_GROUP_ID
                )
                assert platform_supports_document(svc, dm_msg) is True

                # 1) Small inline document with reply_to fallback on HTTP 400
                small_pdf = b"%PDF-1.7 tiny report"
                res1 = await send_platform_document(
                    svc,
                    grp_msg,
                    small_pdf,
                    filename="report.pdf",
                    mime_type="application/pdf",
                    caption="调研报告",
                    reply_to="7001",
                )
                assert res1["message_id"].isdigit()
                doc_reqs = [r for r in tg_requests if r[0] == "sendDocument"]
                assert (
                    len(doc_reqs) == 2
                )  # initial reply attempt + fallback without reply_parameters
                assert b"report.pdf" in doc_reqs[-1][1]
                assert small_pdf in doc_reqs[-1][1]
                assert "调研报告".encode() in doc_reqs[-1][1]

                # 2) Large chunked (> 300 KiB) ZIP document delivered over PluginBus Blob
                large_zip = b"PK\x03\x04" + (b"Z" * 320_000)
                res2 = await send_platform_document(
                    svc,
                    dm_msg,
                    large_zip,
                    filename="archive.zip",
                    mime_type="application/zip",
                    proactive=True,
                )
                assert res2["message_id"].isdigit()
                assert large_zip in tg_requests[-1][1]

                # 3) Image via send_platform_image (proactive synthetic timestamp)
                png_bytes = _make_image_bytes("PNG")
                res_img = await send_platform_image(
                    svc,
                    dm_msg,
                    png_bytes,
                    mime_type="image/png",
                    filename="plot.png",
                    proactive=True,
                )
                assert res_img["message_id"].isdigit()
                assert tg_requests[-1][0] == "sendPhoto"
                assert png_bytes in tg_requests[-1][1]

                # 4) Rejections: forbidden extension, traversal name, empty, >10 MiB, unauthorized
                with pytest.raises(Rejected, match="invalid_document_filename"):
                    await send_platform_document(svc, grp_msg, b"x=1", filename=".env")
                with pytest.raises(Rejected, match="invalid_document_filename"):
                    await send_platform_document(svc, grp_msg, b"echo 1", filename="evil.sh")
                with pytest.raises(Rejected, match="invalid_document"):
                    await send_platform_document(svc, grp_msg, b"", filename="empty.txt")
                with pytest.raises(Rejected, match="document_payload_too_large"):
                    await send_platform_document(
                        svc, grp_msg, b"a" * (10 * 1024 * 1024 + 1), filename="too_big.pdf"
                    )
                unauth_grp = _make_tg_msg(
                    kind="group", user_id=TG_OWNER_UID, conversation_id="-100999"
                )
                with pytest.raises(Rejected, match="reply_invalidated"):
                    await send_platform_document(svc, unauth_grp, b"hi", filename="a.txt")
            finally:
                await plugin.close()
                if bridge.server_task is not None and not bridge.server_task.done():
                    bridge.server_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await bridge.server_task
