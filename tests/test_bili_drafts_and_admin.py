"""Tests for encrypted Bilibili dynamic drafts, kernel bridge frames, Gemini wire, and Admin API."""

from __future__ import annotations

import asyncio
import base64
import gzip
import io
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from hakimi.audio_media import ModelAudio
from hakimi.bili_bridge import (
    BiliBridge,
    RemoteBiliWatcher,
    _coin_balance_from_account,
    _handle_bili_draft_create,
    _handle_bili_owner_dm_video,
    _send_owner_bili_dm_reply,
)
from hakimi.bili_drafts import (
    MAX_DRAFT_IMAGE_BYTES,
    MAX_PENDING_DRAFTS,
    BiliDraftStore,
    sanitize_draft_image,
)
from hakimi.db_backup import (
    DatabaseBackup,
    decrypt_backup_bytes,
    verify_encrypted_backup,
)
from hakimi.gemini_generate import (
    GenerateRequest,
    _build_non_chat_system_instruction,
    _validate_media_constraints,
)
from hakimi.gemini_wire import BILI_SELECTION_RESPONSE_SCHEMA, WireBiliPick
from hakimi.generation_policy import Scenario
from hakimi.media import ModelImage
from hakimi.models import Video
from hakimi.plugin_bus.protocol import _NODE_BRIDGE_PLUGIN_ACTIONS
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi.video_files import ModelVideo
from hakimi.video_watch import VideoAnalysis
from tests.fakes import FakeBili, FakeGateway, FakeSender
from tests.test_admin import admin_api as admin_api

BV_SAMPLE = "BV1xx411c7mD"


def _make_png_bytes(width: int = 32, height: int = 24, *, color=(20, 120, 220, 180)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGBA", (width, height), color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_with_exif_bytes() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (40, 30), (100, 150, 200))
    exif = img.getexif()
    exif[0x010E] = "SECRET-EXIF-COMMENT"
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


class _FakeNodeTransport:
    def __init__(self, *, online: bool = True) -> None:
        self.online = online
        self.capabilities = [
            "bili.request",
            "bili.video_fetch",
            "bili.upload_bfs",
            "bili.dynamic_create",
        ]
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.upload_error: Exception | None = None
        self.create_error: Exception | None = None
        self.dyn_id_str: str = "998877665544332211"

    def connected(self) -> bool:
        return self.online

    async def call(
        self,
        action: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ):
        self.calls.append((action, params))
        if not self.online:
            raise Rejected("node_disconnected")
        if action == "bili.upload_bfs":
            if self.upload_error is not None:
                raise self.upload_error
            return {
                "image_url": "https://i0.hdslb.com/bfs/new_dyn/demo123.jpg",
                "image_width": 32,
                "image_height": 24,
            }
        if action == "bili.dynamic_create":
            if self.create_error is not None:
                raise self.create_error
            return {"dyn_id_str": self.dyn_id_str}
        if action == "bili.request":
            return {"code": 0, "data": {}}
        raise Rejected("node_action_forbidden")


def _make_service(settings, store, *, gateway=None, node_transport=None):
    gw = gateway or FakeGateway()
    nt = node_transport or _FakeNodeTransport()
    svc = Service(
        settings,
        store,
        gw,
        FakeBili(
            [
                Video(
                    bvid=BV_SAMPLE,
                    mid="12345",
                    title="Demo",
                    description="Desc",
                    author="UP",
                    published_at=1,
                )
            ]
        ),
        FakeSender(),
        node_transport=nt,
    )
    return svc, gw, nt


# ---------------------------------------------------------------------------
# Protocol & Gemini Wire / Generate Tests
# ---------------------------------------------------------------------------


def test_protocol_node_bridge_actions_keep_publish_and_media_kernel_only():
    bili_actions = _NODE_BRIDGE_PLUGIN_ACTIONS["bilibili_surf"]
    assert "bili.danmaku_sample" in bili_actions
    for kernel_only in (
        "bili.video_fetch",
        "bili.media_chunk",
        "bili.media_release",
        "bili.upload_bfs",
        "bili.dynamic_create",
    ):
        assert kernel_only not in bili_actions
        assert all(kernel_only not in acts for acts in _NODE_BRIDGE_PLUGIN_ACTIONS.values())


def test_wire_bili_pick_includes_coin_and_follow_up_in_required_schema():
    pick = WireBiliPick(bvid=BV_SAMPLE)
    assert pick.coin is False
    assert pick.follow_up is False
    pick_schema = BILI_SELECTION_RESPONSE_SCHEMA["$defs"]["WireBiliPick"]
    assert {
        "bvid",
        "like",
        "favorite",
        "coin",
        "follow_up",
        "share_owner",
        "private_topic_ref",
    } <= set(pick_schema["required"])
    ctx = SimpleNamespace(persona="", private_owner=False, instruction="")
    req = GenerateRequest(payload={}, subject="s", scenario=Scenario.BILI_SELECTION)
    sys_prompt = _build_non_chat_system_instruction(
        req,
        scenario=Scenario.BILI_SELECTION,
        context=ctx,
        self_id="10000",
        platform="onebot",
        channel_prompt="",
        is_voice_companion=False,
        is_screen_watch=False,
        storyboard_images=False,
    )
    assert "coin" in sys_prompt
    assert "follow_up" in sys_prompt


def test_gemini_generate_media_constraints_nas_audio_keyframes():
    audio = ModelAudio(
        data=base64.b64encode(b"ID3-fake-mp3").decode("ascii"),
        mime_type="audio/mp3",
        duration_sec=120.0,
        byte_size=12,
    )
    img = ModelImage(
        data=base64.b64encode(_make_png_bytes()).decode("ascii"),
        mime_type="image/jpeg",
        digest="a" * 64,
        resolution="high",
    )

    # Permitted: BILIBILI_SUMMARY + nas_audio_keyframes, 1 audio, <=1 image, no video
    req_ok_with_img = GenerateRequest(
        payload={"analysis_mode": "nas_audio_keyframes"},
        subject="s",
        summary=True,
        images=[img],
        audios=[audio],
    )
    sb, nas_ak = _validate_media_constraints(
        req_ok_with_img, Scenario.BILIBILI_SUMMARY, [img], [audio]
    )
    assert sb is False
    assert nas_ak is True

    req_ok_audio_only = GenerateRequest(
        payload={"analysis_mode": "nas_audio_keyframes"},
        subject="s",
        summary=True,
        audios=[audio],
    )
    sb2, nas_ak2 = _validate_media_constraints(
        req_ok_audio_only, Scenario.BILIBILI_SUMMARY, [], [audio]
    )
    assert sb2 is False
    assert nas_ak2 is True

    # Forbidden: audio + video mix
    fake_video = ModelVideo(
        name="files/hv-" + "0" * 32,
        uri="https://generativelanguage.googleapis.com/v1beta/files/hv-" + "0" * 32,
        mime_type="video/mp4",
        duration=30.0,
    )
    req_mix = GenerateRequest(
        payload={"analysis_mode": "nas_audio_keyframes"},
        subject="s",
        summary=True,
        audios=[audio],
        video=fake_video,
    )
    with pytest.raises(Rejected, match="audio_video_mixed_forbidden"):
        _validate_media_constraints(req_mix, Scenario.BILIBILI_SUMMARY, [], [audio])

    # Forbidden: audio on BILIBILI_SUMMARY without nas_audio_keyframes analysis_mode
    req_wrong_mode = GenerateRequest(
        payload={"analysis_mode": "text"},
        subject="s",
        summary=True,
        audios=[audio],
    )
    with pytest.raises(Rejected, match="invalid_generation_audios"):
        _validate_media_constraints(req_wrong_mode, Scenario.BILIBILI_SUMMARY, [], [audio])

    # Forbidden: >1 audio or >1 image with nas_audio_keyframes
    with pytest.raises(Rejected, match="invalid_generation_audios"):
        _validate_media_constraints(
            req_ok_with_img, Scenario.BILIBILI_SUMMARY, [img], [audio, audio]
        )
    with pytest.raises(Rejected, match="invalid_generation_audios"):
        _validate_media_constraints(req_ok_with_img, Scenario.BILIBILI_SUMMARY, [img, img], [audio])


# ---------------------------------------------------------------------------
# Encrypted Draft Store & Image Sanitization Tests
# ---------------------------------------------------------------------------


def test_sanitize_draft_image_strips_exif_and_handles_decompression_bomb(monkeypatch):
    raw_exif = _make_jpeg_with_exif_bytes()
    assert b"SECRET-EXIF-COMMENT" in raw_exif
    sanitized = sanitize_draft_image(raw_exif)
    assert sanitized["mime_type"] == "image/jpeg"
    decoded = base64.b64decode(sanitized["data_b64"])
    assert len(decoded) <= MAX_DRAFT_IMAGE_BYTES
    assert b"SECRET-EXIF-COMMENT" not in decoded
    with Image.open(io.BytesIO(decoded)) as out_img:
        assert out_img.mode == "RGB"
        assert out_img.format == "JPEG"
        assert len(out_img.getexif()) == 0

    def _raise_bomb(*_a, **_kw):
        raise Image.DecompressionBombError("bomb")

    monkeypatch.setattr(Image, "open", _raise_bomb)
    with pytest.raises(Rejected, match="bili_draft_image_dimensions"):
        sanitize_draft_image(_make_png_bytes())


@pytest.mark.sqlite_durable
async def test_bili_drafts_auto_migration_encryption_and_restart_recovery(
    settings, store, tmp_path
):
    svc, gw, nt = _make_service(settings, store)
    # Existing DB opened without bili_dynamic_drafts table yet; initialize() auto-migrates cleanly.
    row_before = await store.one(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bili_dynamic_drafts'"
    )
    assert row_before is None

    drafts = svc.bili_drafts
    await drafts.initialize()
    row_after = await store.one(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bili_dynamic_drafts'"
    )
    assert row_after is not None

    img_b64 = base64.b64encode(_make_png_bytes()).decode("ascii")
    created = await drafts.create_draft(
        text="今天在 B 站刷到了超有趣的物理科普视频~",
        source="patrol",
        topic_hint="物理科普",
        source_ref=BV_SAMPLE,
        images=[{"data_b64": img_b64, "mime_type": "image/png"}],
        budget_lane="patrol",
    )
    assert created["status"] == "pending_approval"
    assert created["image_count"] == 1
    assert any(c[0] == "screen" and c[3].get("purpose") == "output" for c in gw.calls)

    # Confirm ciphertext at rest (plaintext NOT stored in SQLite BLOB)
    raw_row = await store.one(
        "SELECT payload FROM bili_dynamic_drafts WHERE id=?", (created["id"],)
    )
    assert raw_row is not None
    assert "物理科普".encode() not in raw_row["payload"]

    # Retrieve image bytes as sanitized JPEG
    img_bytes, mime = await drafts.get_image_bytes(created["id"], 0)
    assert mime == "image/jpeg"
    assert img_bytes.startswith(b"\xff\xd8")

    # Simulate crash mid-publish (approved_publishing) -> restart marks publish_uncertain
    async with store.transaction():
        await store.db.execute(
            "UPDATE bili_dynamic_drafts SET status='approved_publishing' WHERE id=?",
            (created["id"],),
        )
    restarted = BiliDraftStore(svc)
    await restarted.initialize()
    recovered = await restarted.get_draft(created["id"])
    assert recovered["status"] == "publish_uncertain"
    assert recovered["error_code"] == "interrupted"

    # Encrypted SQLite backup & restore preserves bili_dynamic_drafts intact (still ciphertext)
    backup = DatabaseBackup(settings, store)
    snap = await backup.snapshot_once(now=1_700_000_000.0, upload_drive=False)
    assert snap["drive_uploaded"] is False
    enc_path = Path(snap["path"])
    key = settings.encryption_key.get_secret_value()
    verified = await asyncio.to_thread(verify_encrypted_backup, enc_path, key)
    assert verified["ok"] is True

    def _restore_and_read() -> tuple[list[tuple[Any, ...]], tuple[Any, ...] | None]:
        gz_bytes = decrypt_backup_bytes(enc_path.read_bytes(), key)
        restored_path = tmp_path / "restored-drafts.sqlite3"
        restored_path.write_bytes(gzip.decompress(gz_bytes))
        conn = sqlite3.connect(restored_path)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchall()
            row = conn.execute(
                "SELECT id, status, error_code, payload FROM bili_dynamic_drafts WHERE id=?",
                (created["id"],),
            ).fetchone()
            return integrity, row
        finally:
            conn.close()

    integrity, restored_row = await asyncio.to_thread(_restore_and_read)
    assert integrity == [("ok",)]
    assert restored_row is not None
    assert restored_row[0] == created["id"]
    assert restored_row[1] == "publish_uncertain"
    assert restored_row[2] == "interrupted"
    assert "物理科普".encode() not in restored_row[3]
    opened = store.vault.open("bili-dyn-draft:" + created["id"], restored_row[3])
    assert opened["text"] == "今天在 B 站刷到了超有趣的物理科普视频~"
    assert opened["topic_hint"] == "物理科普"
    assert len(opened["images"]) == 1
    assert base64.b64decode(opened["images"][0]["data_b64"]).startswith(b"\xff\xd8")


async def test_bili_drafts_limits_secret_scrubbing_and_publish_state_machine(settings, store):
    svc, gw, nt = _make_service(settings, store)
    svc.bili_watcher.creds = {"sessdata": "s_val_12345678", "bili_jct": "jct_val_987654"}
    svc.secrets.append("s_val_12345678")

    drafts = svc.bili_drafts
    await drafts.initialize()

    # Secret scrubbing blocks configured secret & credential patterns BEFORE persisting
    with pytest.raises(Rejected, match="bili_draft_secret_blocked"):
        await drafts.create_draft(text="不小心贴了 s_val_12345678 进去", source="admin")
    with pytest.raises(Rejected, match="bili_draft_secret_blocked"):
        await drafts.create_draft(text="API_KEY=sk-1234567890abcdef1234", source="admin")
    assert await drafts.pending_count() == 0

    # AI output screening blocks unsafe draft before persisting
    gw.block_purpose = "output"
    with pytest.raises(Rejected, match="content_blocked"):
        await drafts.create_draft(text="会被拦截的内容", source="admin")
    gw.block_purpose = None
    assert await drafts.pending_count() == 0

    # Length & image count bounds
    with pytest.raises(Rejected, match="bili_draft_text_too_long"):
        await drafts.create_draft(text="字" * 501, source="admin")
    img_item = {
        "data_b64": base64.b64encode(_make_png_bytes()).decode("ascii"),
        "mime_type": "image/png",
    }
    with pytest.raises(Rejected, match="bili_draft_too_many_images"):
        await drafts.create_draft(text="五张图", source="admin", images=[img_item] * 5)

    # Approve forbidden for non-kernel callers
    d1 = await drafts.create_draft(text="准备发布喵~", source="patrol", images=[img_item])
    with pytest.raises(Rejected, match="bili_draft_approval_forbidden"):
        await drafts.approve_and_publish(d1["id"], approved_by="plugin")

    # Happy path approve_and_publish -> uploads BFS image then publishes dynamic
    pub = await drafts.approve_and_publish(d1["id"], approved_by="admin")
    assert pub["status"] == "published"
    assert pub["dyn_id_str"] == "998877665544332211"
    assert pub["published_at"] is not None
    assert [c[0] for c in nt.calls] == ["bili.upload_bfs", "bili.dynamic_create"]
    assert nt.calls[1][1]["pics"][0]["img_src"] == "https://i0.hdslb.com/bfs/new_dyn/demo123.jpg"

    # Double publish prevented
    with pytest.raises(Rejected, match="bili_draft_not_pending"):
        await drafts.approve_and_publish(d1["id"], approved_by="admin")

    # Timeout after dispatch -> publish_uncertain (NEVER auto-retry!)
    nt.calls.clear()
    d2 = await drafts.create_draft(text="测试超时状态", source="admin")
    nt.create_error = Rejected("node_rpc_timeout")
    uncertain = await drafts.approve_and_publish(d2["id"], approved_by="owner_private")
    assert uncertain["status"] == "publish_uncertain"
    assert uncertain["error_code"] == "node_rpc_timeout"
    assert len(nt.calls) == 1
    nt.create_error = None

    # Node offline -> failed with node_offline
    d3 = await drafts.create_draft(text="测试离线失败", source="admin")
    nt.online = False
    failed = await drafts.approve_and_publish(d3["id"], approved_by="admin")
    assert failed["status"] == "failed"
    assert failed["error_code"] == "node_offline"
    nt.online = True

    # Max 20 pending drafts limit
    for i in range(MAX_PENDING_DRAFTS):
        await drafts.create_draft(text=f"待审批草稿 #{i}", source="admin")
    with pytest.raises(Rejected, match="bili_draft_queue_full"):
        await drafts.create_draft(text="第 21 条应被拒", source="admin")


# ---------------------------------------------------------------------------
# Kernel Bridge Domain Frame Handlers Tests
# ---------------------------------------------------------------------------


async def test_bili_draft_create_frame_enforces_policy_and_daily_limit(settings, store):
    svc, _gw, _nt = _make_service(settings, store)
    sent_frames: list[dict[str, Any]] = []

    class _FakeBus:
        def __init__(self):
            self.s = settings
            self.store = store
            self.service = svc

        def clock(self):
            return 1700000000.0

        async def table_exists(self, name: str) -> bool:
            row = await store.one(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            )
            return row is not None

        async def send_frame(self, _session, frame):
            sent_frames.append(frame)

    bus = _FakeBus()
    session = SimpleNamespace(plugin_id="bilibili_surf", proxy=SimpleNamespace(enabled=True))

    # Default policy has allow_dynamic_draft=False -> rejected
    await _handle_bili_draft_create(bus, session, {"id": "r1", "text": "巡逻想发条动态"})
    assert sent_frames[-1] == {
        "type": "kernel.result",
        "id": "r1",
        "ok": False,
        "error": "bili_dynamic_draft_disabled",
    }

    # Enable allow_dynamic_draft=True, daily_draft_limit=1 in admin_config
    await store.runtime.save_config(
        "bili_account",
        {"enabled": True, "allow_dynamic_draft": True, "daily_draft_limit": 1},
    )
    # Plugin frame attempting to spoof privileged source="owner_chat" must downgrade to "plugin"
    # and count against daily_draft_limit=1.
    await _handle_bili_draft_create(
        bus,
        session,
        {"id": "r2", "text": "巡逻发现好玩视频", "source": "owner_chat", "source_ref": BV_SAMPLE},
    )
    assert sent_frames[-1]["ok"] is True
    assert sent_frames[-1]["result"]["draft"]["status"] == "pending_approval"
    assert sent_frames[-1]["result"]["draft"]["source"] == "plugin"

    # Second draft on same day hits daily_draft_limit=1 (even if spoofing owner_chat/admin)
    await _handle_bili_draft_create(
        bus,
        session,
        {"id": "r3", "text": "第二条应触发限额", "source": "owner_chat"},
    )
    assert sent_frames[-1]["ok"] is False
    assert sent_frames[-1]["error"] == "bili_draft_daily_limit"


async def test_bili_owner_dm_video_frame_and_optional_dm_reply(settings, store, monkeypatch):
    svc, _gw, nt = _make_service(settings, store)
    svc.bili_watcher.creds = {"sessdata": "sess_abc12345", "bili_jct": "jct_xyz98765"}
    svc.bili_watcher.account = {"mid": "888888"}
    sent_frames: list[dict[str, Any]] = []
    proactive_enqueued: list[tuple[str, str]] = []
    analyze_calls: list[tuple[str, dict[str, Any]]] = []

    async def _fake_analyze(bvid, material, subject, lane, **kwargs):
        analyze_calls.append((bvid, material))
        return VideoAnalysis(
            text="这个视频讲得超清楚喵！", material_scope="full_subtitle", mode="nas_video"
        )

    async def _fake_enqueue(kind, text, **kwargs):
        proactive_enqueued.append((kind, text))
        return "dm-1"

    monkeypatch.setattr(svc.video_watch, "analyze", _fake_analyze)
    svc.bili_watcher.public_material = svc.bili.material
    svc.proactive.enqueue = _fake_enqueue
    monkeypatch.setattr(type(svc.proactive), "delivery_enabled", property(lambda _self: True))

    class _FakeBus:
        def __init__(self):
            self.s = settings
            self.store = store
            self.service = svc

        def clock(self):
            return 1700000100.0

        async def table_exists(self, name: str) -> bool:
            row = await store.one(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            )
            return row is not None

        async def send_frame(self, _session, frame):
            sent_frames.append(frame)

    bus = _FakeBus()
    session = SimpleNamespace(plugin_id="bilibili_surf", proxy=SimpleNamespace(enabled=True))

    # Disabled by default
    await _handle_bili_owner_dm_video(bus, session, {"id": "d1", "bvid": BV_SAMPLE, "page": 2})
    assert sent_frames[-1]["ok"] is False
    assert sent_frames[-1]["error"] == "owner_dm_watch_disabled"

    # Enable owner_dm_watch + owner_bili_uid + allow_owner_dm_reply
    policy = {
        "enabled": True,
        "owner_bili_uid": "123456789",
        "enable_owner_dm_watch": True,
        "allow_owner_dm_reply": True,
    }
    await store.runtime.save_config("bili_account", policy)

    # Stranger sender_uid MUST be rejected
    await _handle_bili_owner_dm_video(
        bus, session, {"id": "d2", "bvid": BV_SAMPLE, "sender_uid": "999999"}
    )
    assert sent_frames[-1]["ok"] is False
    assert sent_frames[-1]["error"] == "owner_dm_sender_mismatch"

    # Matching Owner UID accepted & analyzed
    await _handle_bili_owner_dm_video(
        bus,
        session,
        {
            "id": "d3",
            "bvid": BV_SAMPLE,
            "page": 2,
            "title": "好片",
            "seqno": "42",
            "sender_uid": "123456789",
        },
    )
    assert sent_frames[-1]["ok"] is True
    assert sent_frames[-1]["result"]["accepted"] is True
    if svc.background_tasks:
        await asyncio.gather(*list(svc.background_tasks))
    assert len(analyze_calls) == 1
    assert analyze_calls[0][0] == BV_SAMPLE
    assert analyze_calls[0][1]["page"] == 2
    assert len(proactive_enqueued) == 1
    assert BV_SAMPLE in proactive_enqueued[0][1]
    # Optional Bilibili DM reply sent STRICTLY to owner_bili_uid via `post` (not `data`)
    vc_calls = [c for c in nt.calls if c[0] == "bili.request" and c[1].get("origin") == "vc"]
    assert len(vc_calls) == 1
    assert "data" not in vc_calls[0][1]
    assert vc_calls[0][1]["post"]["msg[receiver_id]"] == "123456789"
    assert vc_calls[0][1]["post"]["msg[receiver_type]"] == "1"
    assert vc_calls[0][1]["post"]["msg[msg_type]"] == "1"

    # Secret text is scrubbed/blocked before ever reaching Bilibili DM `post` payload
    svc.secrets.append("super_secret_dm_token_999")
    prev_vc_count = len(nt.calls)
    await _send_owner_bili_dm_reply(
        svc,
        owner_uid="123456789",
        text="不小心带了 super_secret_dm_token_999",
        now=1_700_000_000.0,
    )
    assert len(nt.calls) == prev_vc_count


# ---------------------------------------------------------------------------
# Admin API Pinned JSON Contract Tests
# ---------------------------------------------------------------------------


async def test_bili_account_admin_full_suite_endpoints(admin_api, monkeypatch):
    app, client, _gateway = admin_api
    svc = app.state.service
    nt = _FakeNodeTransport(online=True)
    svc.node_transport = nt
    svc.bili_watcher.creds = {"sessdata": "s_admin_12345678", "bili_jct": "jct_admin_987654"}

    # Mock follows & inbox RPCs on watcher
    follows_state = [
        {
            "mid": "54321",
            "uname": "科普君",
            "reason": "内容很硬核",
            "source_bvid": BV_SAMPLE,
            "followed_at": 1700000000.0,
            "status": "followed",
        }
    ]

    async def _list_follows():
        active = [x for x in follows_state if x["status"] != "unfollowed"]
        return {"items": list(follows_state), "total": len(active), "max_total": 20}

    async def _unfollow(mid: str):
        for x in follows_state:
            if x["mid"] == mid:
                x["status"] = "unfollowed"
        return {"ok": True, "mid": mid, "status": "unfollowed"}

    async def _poll_inbox():
        return {
            "ok": True,
            "owner_dm_videos": 1,
            "inbox_counts": {"reply": 2, "at": 1, "like": 5},
            "summary": "收到 1 条投喂和 2 条回复",
        }

    svc.bili_watcher.list_follows = _list_follows
    svc.bili_watcher.unfollow_up = _unfollow
    svc.bili_watcher.poll_inbox = _poll_inbox

    # 1. GET & PUT "" (policy + coin_balance / auto_followed_count / pending_drafts_count)
    st = await client.get("/admin/api/bili-account")
    assert st.status_code == 200
    st_json = st.json()
    assert "coin_balance" in st_json
    assert "auto_followed_count" in st_json
    assert st_json["pending_drafts_count"] == 0

    # Invalid policy: allow_owner_dm_reply without owner_bili_uid -> 400
    bad_pol = await client.put(
        "/admin/api/bili-account",
        json={"enabled": True, "allow_owner_dm_reply": True},
    )
    assert bad_pol.status_code == 400

    # Valid Tier 1-3 policy update
    good_pol = await client.put(
        "/admin/api/bili-account",
        json={
            "enabled": True,
            "allow_like": True,
            "allow_coin": True,
            "daily_coin_limit": 2,
            "coin_multiply": 1,
            "min_coin_balance_reserve": 20,
            "allow_follow": True,
            "max_auto_follow_total": 15,
            "owner_bili_uid": "123456789",
            "enable_owner_dm_watch": True,
            "allow_owner_dm_reply": True,
            "enable_inbox_digest": True,
            "allow_dynamic_draft": True,
            "daily_draft_limit": 3,
        },
    )
    assert good_pol.status_code == 200
    assert good_pol.json()["config"]["allow_dynamic_draft"] is True

    # 2. GET /follows & DELETE /follows/{mid}
    fl = await client.get("/admin/api/bili-account/follows")
    assert fl.status_code == 200
    assert fl.json()["total"] == 1
    assert fl.json()["max_total"] == 20
    bad_mid = await client.delete("/admin/api/bili-account/follows/not-a-mid")
    assert bad_mid.status_code == 400
    unfl = await client.delete("/admin/api/bili-account/follows/54321")
    assert unfl.status_code == 200
    assert unfl.json() == {"ok": True, "mid": "54321", "status": "unfollowed"}

    # 3. Drafts CRUD + image binary + approve + reject
    img_b64 = base64.b64encode(_make_png_bytes()).decode("ascii")
    cr = await client.post(
        "/admin/api/bili-account/drafts",
        json={
            "text": "管理台创建的测试动态草稿",
            "topic_hint": "日常",
            "images": [{"data_b64": img_b64, "mime_type": "image/png"}],
        },
    )
    assert cr.status_code == 200
    draft = cr.json()["draft"]
    draft_id = draft["id"]
    assert draft["status"] == "pending_approval"
    assert draft["image_count"] == 1

    # Pending count reflected in GET ""
    assert (await client.get("/admin/api/bili-account")).json()["pending_drafts_count"] == 1

    # GET /drafts (no query params per AdminAuth admin_query_forbidden invariant)
    lst = await client.get("/admin/api/bili-account/drafts")
    assert lst.status_code == 200
    assert lst.json()["pending_count"] == 1
    assert lst.json()["items"][0]["id"] == draft_id
    # Query strings remain globally rejected by AdminAuth (anti-token-leakage)
    assert (
        await client.get("/admin/api/bili-account/drafts?status=pending_approval")
    ).status_code == 400
    # Store-level status filter works directly
    filtered = await svc.bili_drafts.list_drafts(status="pending_approval")
    assert len(filtered["items"]) == 1 and filtered["items"][0]["id"] == draft_id
    assert (await svc.bili_drafts.list_drafts(status="published"))["items"] == []

    # GET /drafts/{id}/image/0 returns raw image/jpeg (Bearer auth, no query token)
    img_resp = await client.get(f"/admin/api/bili-account/drafts/{draft_id}/image/0")
    assert img_resp.status_code == 200
    assert img_resp.headers["content-type"].startswith("image/jpeg")
    assert img_resp.content.startswith(b"\xff\xd8")
    # Query token & wrong Bearer rejected
    assert (
        await client.get(f"/admin/api/bili-account/drafts/{draft_id}/image/0?token=test")
    ).status_code == 400
    unauth_img = await client.get(
        f"/admin/api/bili-account/drafts/{draft_id}/image/0",
        headers={"Authorization": "Bearer wrong"},
    )
    assert unauth_img.status_code == 401

    # PUT /drafts/{id} edits pending text
    upd = await client.put(
        f"/admin/api/bili-account/drafts/{draft_id}",
        json={"text": "编辑后的动态正文"},
    )
    assert upd.status_code == 200
    assert upd.json()["draft"]["text"] == "编辑后的动态正文"

    # POST /drafts/{id}/approve publishes via node_transport
    appr = await client.post(f"/admin/api/bili-account/drafts/{draft_id}/approve")
    assert appr.status_code == 200
    assert appr.json()["draft"]["status"] == "published"
    assert appr.json()["draft"]["dyn_id_str"] == "998877665544332211"

    # Create another draft -> reject -> delete
    cr2 = await client.post("/admin/api/bili-account/drafts", json={"text": "待驳回草稿"})
    d2_id = cr2.json()["draft"]["id"]
    rej = await client.post(
        f"/admin/api/bili-account/drafts/{d2_id}/reject",
        json={"reason": "文案还要改改"},
    )
    assert rej.status_code == 200
    assert rej.json()["draft"]["status"] == "rejected"
    dele = await client.delete(f"/admin/api/bili-account/drafts/{d2_id}")
    assert dele.status_code == 200
    assert dele.json() == {"ok": True, "id": d2_id}

    # 4. POST /check-inbox
    inbox = await client.post("/admin/api/bili-account/check-inbox")
    assert inbox.status_code == 200
    assert inbox.json() == {
        "ok": True,
        "owner_dm_videos": 1,
        "inbox_counts": {"reply": 2, "at": 1, "like": 5},
        "summary": "收到 1 条投喂和 2 条回复",
    }


async def test_remote_bili_watcher_proxy_methods_and_publish_credentials(settings, store):
    assert BiliBridge is RemoteBiliWatcher
    svc, _gw, _nt = _make_service(settings, store)
    now = [1_700_000_000.0]
    bridge = BiliBridge(svc, clock=lambda: now[0])

    rpc_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeProxy:
        enabled = True
        _session = SimpleNamespace(ready=True, closed=False)

        async def call_raw_rpc(self, method: str, params: dict[str, Any], **kwargs: Any):
            rpc_calls.append((method, dict(params)))
            if method == "bili.search":
                return {"items": [{"bvid": BV_SAMPLE, "title": "测试结果"}], "count": 1}
            if method == "bili.trending":
                return {
                    "rid": params.get("rid", 0),
                    "items": [{"bvid": BV_SAMPLE, "title": "热门"}],
                }
            if method == "bili.browse":
                return {"items": [{"bvid": BV_SAMPLE}], "total": 1}
            if method == "bili.follows.list":
                return {
                    "items": [{"mid": "54321", "uname": "测试UP", "status": "followed"}],
                    "total": 1,
                    "max_total": 20,
                }
            if method == "bili.follows.unfollow":
                return {"ok": True, "mid": params["mid"], "status": "unfollowed"}
            if method == "bili.inbox.poll":
                return {
                    "ok": True,
                    "owner_dm_videos": 0,
                    "inbox_counts": {"reply": 1, "at": 0, "like": 2},
                    "summary": "1 条回复",
                }
            if method == "bili.public_material":
                return {
                    "bvid": params["video"]["bvid"],
                    "title": "分P测试",
                    "description": "desc",
                    "author": "UP",
                    "duration": 90,
                    "subtitle": "",
                    "comments": [],
                    "danmaku": ["弹幕1"],
                    "page": params.get("page", 1),
                    "pages_count": 3,
                    "subtitle_source": "none",
                }
            raise AssertionError(f"unexpected RPC {method}")

    fake_proxy = _FakeProxy()
    bridge._proxy = lambda: fake_proxy  # type: ignore[method-assign]
    bridge._online_proxy = lambda: fake_proxy  # type: ignore[method-assign]

    # Proxy RPC methods forward validated payloads cleanly
    s_res = await bridge.search("猫猫", limit=5)
    assert s_res["keyword"] == "猫猫" and len(s_res["items"]) == 1
    t_res = await bridge.trending(rid=36, limit=6)
    assert t_res["rid"] == 36 and len(t_res["items"]) == 1
    b_res = await bridge.browse("history", limit=4)
    assert b_res["kind"] == "history" and len(b_res["items"]) == 1
    with pytest.raises(Rejected, match="invalid_browse_kind"):
        await bridge.browse("invalid_kind")
    f_res = await bridge.list_follows()
    assert f_res["total"] == 1 and f_res["max_total"] == 20
    u_res = await bridge.unfollow_up("54321")
    assert u_res["status"] == "unfollowed"
    with pytest.raises(Rejected, match="invalid_mid"):
        await bridge.unfollow_up("bad-mid")
    i_res = await bridge.poll_inbox()
    assert i_res["ok"] is True
    pm = await bridge.public_material(BV_SAMPLE, page=3)
    assert pm["page"] == 3 and pm["pages_count"] == 3

    methods = [m for m, _ in rpc_calls]
    assert methods == [
        "bili.search",
        "bili.trending",
        "bili.browse",
        "bili.follows.list",
        "bili.follows.unfollow",
        "bili.inbox.poll",
        "bili.public_material",
    ]
    assert rpc_calls[-1][1]["page"] == 3

    # Kernel-only publish_credentials reads KV credentials and respects stored risk cooldown
    await bridge._kv_set(
        "credentials",
        {"sessdata": "kv_sess_12345678", "bili_jct": "kv_jct_987654", "buvid3": "b3"},
    )
    creds = await bridge.publish_credentials()
    assert creds["sessdata"] == "kv_sess_12345678"
    assert creds["bili_jct"] == "kv_jct_987654"

    await bridge._kv_set("account_state", {"blocked_until": now[0] + 600.0})
    with pytest.raises(Rejected, match="bili_account_cooling_down"):
        await bridge.publish_credentials()

    # _coin_balance_from_account prefers account["coin_balance"] (incl. 0) before fallback "money"
    assert _coin_balance_from_account({"account": {"mid": "123", "coin_balance": 42.5}}) == 42.5
    assert (
        _coin_balance_from_account({"account": {"mid": "123", "coin_balance": 0, "money": 99}}) == 0
    )
    assert _coin_balance_from_account({"account": {"mid": "123", "money": 18}}) == 18
    await bridge._kv_set(
        "account_state",
        {"blocked_until": 0.0, "account": {"mid": "99999", "coin_balance": 37.5}},
    )
    offline_snap = await bridge._offline_status_snapshot()
    assert offline_snap["coin_balance"] == 37.5
