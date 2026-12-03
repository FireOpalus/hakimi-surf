"""End-to-end integration tests for Pillars A + B + C Wave 2 wiring."""

from __future__ import annotations

import asyncio
import json
import stat
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.db_backup import (
    DRIVE_BACKUP_PROP,
    DRIVE_OWNER_MEMORY_PROP,
    DatabaseBackup,
    verify_encrypted_backup,
)
from hakimi.drive_client import UPLOAD, FolderDrive
from hakimi.dual_memory import Extraction
from hakimi.embeddings import pack_semantic_vector
from hakimi.models import Message
from hakimi.owner_memory import OwnerMemoryStore
from hakimi.service import Service
from hakimi.work_usage import model_work
from tests.fakes import FakeBili, FakeGateway, FakeSender
from tests.test_admin import TOKEN

ZONE = ZoneInfo("Asia/Shanghai")


def _ts(hour: int, minute: int = 0, day: int = 20) -> float:
    return datetime(2026, 11, day, hour, minute, tzinfo=ZONE).timestamp()


class _FakeEmbedder:
    """Deterministic local semantic embedder producing real E1 768-dim blobs."""

    def __init__(self, *, dim: int = 8) -> None:
        self.dim = dim
        self.calls: list[dict[str, Any]] = []

    def _vec(self, text: str) -> bytes:
        lower = text.lower()
        buckets = [0.05] * self.dim
        if any(k in lower for k in ("丝之歌", "空洞骑士", "silksong")):
            buckets[0] += 1.0
        if any(k in lower for k in ("冰岛", "极光")):
            buckets[1] += 1.0
        if any(k in lower for k in ("红石", "电梯", "minecraft")):
            buckets[2] += 1.0
        if any(k in lower for k in ("胶片", "哈苏", "摄影")):
            buckets[3] += 1.0
        return pack_semantic_vector(buckets)

    async def embed_one(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_QUERY",
        budget_lane: str = "memory",
        subject: str = "embeddings",
        purpose: str = "memory_embed",
    ) -> bytes | None:
        self.calls.append(
            {"text": text, "task_type": task_type, "budget_lane": budget_lane, "purpose": purpose}
        )
        return self._vec(text)

    async def embed_texts(
        self,
        texts: list[str] | tuple[str, ...],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        budget_lane: str = "memory",
        subject: str = "embeddings",
        purpose: str = "memory_embed",
    ) -> list[bytes | None]:
        out: list[bytes | None] = []
        for text in texts:
            self.calls.append(
                {
                    "text": text,
                    "task_type": task_type,
                    "budget_lane": budget_lane,
                    "purpose": purpose,
                }
            )
            out.append(self._vec(text))
        return out


class _GatewayWithEmbedder(FakeGateway):
    def __init__(self) -> None:
        super().__init__()
        self.embeddings = _FakeEmbedder()


def _wire_settings(settings: Any) -> Any:
    return settings.model_copy(
        update={
            "admin_token": SecretStr(TOKEN),
            "onebot_enabled": True,
            "onebot_mode": "http",
            "onebot_api_url": "http://127.0.0.1:3000",
            "onebot_self_id": "10000",
            "owner_qq_id": "20000",
            "onebot_allowed_groups": {"40000"},
            "qq_enabled": False,
            "proactive_dm_enabled": True,
            "quiet_hours": "23:30-08:30",
            "group_policies": {"onebot:40000": "at_only"},
        }
    )


# ---------------------------------------------------------------------------
# 1. Store usage category "embedding" classification + conservation invariant
# ---------------------------------------------------------------------------


async def test_store_usage_category_classifies_embedding_work_across_lanes(store):
    with model_work("embedding.memory_embed", "emb-m1", independent=True):
        rid1 = await store.reserve("embeddings", "memory", Decimal("0.00012"))
        await store.settle(rid1, Decimal("0.00009"), provider="vertex_paid")
    with model_work("embedding.share_resonance", "emb-p1", independent=True):
        rid2 = await store.reserve("embeddings", "proactive", Decimal("0.00010"))
        await store.settle(rid2, Decimal("0.00006"), provider="vertex_paid")
    with model_work("world.plan", "wp-1", independent=True):
        rid3 = await store.reserve("world:planner", "proactive", Decimal("0.00050"))
        await store.settle(rid3, Decimal("0.00040"), provider="vertex_paid")

    overview = await store.usage_overview()
    full = await store.usage()
    assert overview["categories"] == full["categories"]
    by_cat = {c["category"]: c for c in overview["categories"]}
    assert by_cat["embedding"]["amount"] == 150
    assert by_cat["embedding"]["calls"] == 2
    assert by_cat["world_plan"]["amount"] == 400
    assert by_cat["world_plan"]["calls"] == 1
    assert sum(c["amount"] for c in overview["categories"]) == sum(
        row["amount"] for row in overview["lanes"]
    )
    assert sum(c["calls"] for c in overview["categories"]) == sum(
        row["calls"] for row in overview["lanes"]
    )


# ---------------------------------------------------------------------------
# 2. App lifespan wiring + public event subscription + admin endpoints
# ---------------------------------------------------------------------------


async def test_app_lifespan_wiring_public_event_resonance_and_admin_api(settings):
    s = _wire_settings(settings)
    gw = _GatewayWithEmbedder()
    app = create_app(s, gateway_factory=lambda *_: gw, start_workers=False)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers={"Authorization": "Bearer " + TOKEN},
        ) as client,
    ):
        svc = app.state.service
        now_ts = _ts(15, 0)
        svc.world_state.clock = lambda: now_ts
        svc.life_engine.clock = lambda: now_ts
        svc.share_resonance.clock = lambda: now_ts
        qq_mod = svc.modules.get("qq_social")
        if qq_mod is not None:
            qq_mod.connected = lambda: True

        # Verify embedder + Zone 2 owner_memory + share_resonance all wired & initialized
        assert svc.embedder is gw.embeddings
        assert svc.sessions.embedder is gw.embeddings
        assert svc.cloud_memory.embedder is gw.embeddings
        assert svc.owner_memory._initialized is True
        assert svc.share_resonance.ready is True
        assert svc.memory_hub.owner_memory is svc.owner_memory

        # Seed Owner Zone 2 memory & Group A Zone 1 memory
        await svc.owner_memory.record(
            source="owner_chat",
            topic="丝之歌和冰岛",
            text="BOISER私密计划：等丝之歌发售顺便去冰岛看极光",
            entities=("丝之歌", "冰岛"),
            now=now_ts - 300,
        )
        grp_msg = Message(
            platform="onebot",
            bot_id="10000",
            event_id="grp-seed-1",
            user_id="30001",
            conversation_id="40000",
            kind="group",
            text="大家都在等丝之歌发售",
            addressed=True,
            created_at=now_ts - 600,
        )
        await svc.sessions.remember(grp_msg, "大家都在等丝之歌发售", "我也超期待丝之歌！")
        await svc.sessions.dual.snapshot_cold(grp_msg, force=True)
        job = await svc.sessions.dual.claim(grp_msg)
        ext = Extraction.model_validate(
            {
                "profiles": [],
                "chronicles": [
                    {
                        "topic": "丝之歌讨论",
                        "category": "event",
                        "text": "群友们聊过空洞骑士丝之歌的实机演示和期待",
                        "tags": ["丝之歌"],
                        "evidence_seqs": [1],
                    }
                ],
            }
        )
        assert await svc.sessions.dual.commit(grp_msg, job, ext)

        # Publish a private_first event -> MUST NOT enter public resonance
        await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {
                "bvid": "BV1PRIVATE01",
                "title": "丝之歌私密视频",
                "summary": "私聊点播不应该广播",
                "private_first": True,
            },
            now=now_ts,
        )
        if svc.background_tasks:
            await asyncio.gather(*list(svc.background_tasks))
        assert (await svc.store.one("SELECT COUNT(*) FROM pending_shares"))[0] == 0

        # Publish a public Bilibili event -> triggers non-blocking background resonance probe!
        # Global cross-audience Top-1 picks ONLY ONE target (Owner DM wins while Group A is quiet),
        # preventing cross-channel repetition of the same video between Owner DM and Group A!
        await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {
                "bvid": "BV1PUBLIC001",
                "title": "空洞骑士丝之歌全新实机演示",
                "summary": "空洞骑士丝之歌放出最新Boss战实机演示",
            },
            now=now_ts,
        )
        assert svc.background_tasks  # non-blocking tracked background task spawned
        await asyncio.gather(*list(svc.background_tasks))

        owner_pending = await svc.share_resonance.pending_for_context("owner:20000", now=now_ts)
        group_pending = await svc.share_resonance.pending_for_context("onebot:40000", now=now_ts)
        assert len(owner_pending) == 1
        assert len(group_pending) == 0
        assert "冰岛" in json.dumps(owner_pending, ensure_ascii=False)

        # Publish a SECOND public Bilibili event while Owner already has an in-flight ticket ->
        # Owner is suppressed by ticket_in_flight, so Group A gets this distinct topic cleanly
        # with strictly isolated Group A memory (zero Owner memory leak)!
        await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {
                "bvid": "BV1PUBLIC002",
                "title": "空洞骑士丝之歌原声音乐赏析",
                "summary": "空洞骑士丝之歌最新Boss战音乐解析",
            },
            now=now_ts + 30,
        )
        assert svc.background_tasks
        await asyncio.gather(*list(svc.background_tasks))
        group_pending = await svc.share_resonance.pending_for_context(
            "onebot:40000", now=now_ts + 30
        )
        assert len(group_pending) == 1
        assert group_pending[0]["experience"]["ref"] == "BV1PUBLIC002"
        assert "冰岛" not in json.dumps(group_pending, ensure_ascii=False)

        # Admin API exposes decoupled quotas, resonance_enabled, and read-only resonance/owner stats
        st_res = await client.get("/admin/api/life")
        assert st_res.status_code == 200
        body = st_res.json()
        assert body["config"]["resonance_enabled"] is True
        assert body["config"]["max_owner_proactive_per_day"] is None
        assert body["config"]["max_group_proactive_per_day"] is None
        assert body["resonance"]["ready"] is True
        assert body["resonance"]["pending_count"] == 2
        assert body["resonance"]["owner_pending_count"] == 1
        assert body["resonance"]["group_pending_count"] == 1
        assert body["owner_memory"]["ready"] is True
        assert body["owner_memory"]["active_entries"] >= 1
        # Zero plaintext memory content leaks in admin resonance/owner_memory status
        admin_status_json = json.dumps(
            {"resonance": body["resonance"], "owner_memory": body["owner_memory"]},
            ensure_ascii=False,
        )
        assert "冰岛" not in admin_status_json

        # Admin API updates decoupled quotas & resonance_enabled cleanly
        put_res = await client.put(
            "/admin/api/life/rhythm",
            json={
                "schedule": {
                    "max_owner_proactive_per_day": 8,
                    "max_group_proactive_per_day": 2,
                    "resonance_enabled": False,
                },
                "rest": {},
            },
        )
        assert put_res.status_code == 200
        updated = put_res.json()["world"]
        assert updated["config"]["max_owner_proactive_per_day"] == 8
        assert updated["config"]["max_group_proactive_per_day"] == 2
        assert updated["config"]["resonance_enabled"] is False
        assert updated["resonance"]["enabled"] is False


# ---------------------------------------------------------------------------
# 3. service_turn inbound engagement + pending_for_context isolation + janitor
# ---------------------------------------------------------------------------


async def test_service_turn_inbound_engagement_pending_context_and_maintenance(settings, store):
    s = _wire_settings(settings)
    gw = _GatewayWithEmbedder()
    svc = Service(s, store, gw, FakeBili(), FakeSender())
    now_ref = [_ts(15, 0)]
    svc.world_state.clock = lambda: now_ref[0]
    svc.proactive.clock = lambda: now_ref[0]
    svc.life_engine.clock = lambda: now_ref[0]
    svc.share_resonance.clock = lambda: now_ref[0]
    qq_mod = svc.modules.get("qq_social")
    if qq_mod is not None:
        qq_mod.connected = lambda: True

    await svc.owner_memory.initialize()
    await svc.world_state.initialize()
    await svc.life_engine.initialize()
    await svc.proactive.initialize()
    await svc.share_resonance.initialize()

    try:
        # Lower social battery so we observe engagement recovery on Group A reply
        async with store.transaction():
            await store.db.execute("UPDATE world_social_battery SET charge=60.0 WHERE id=1")

        # Seed a recent proactive share for Group A (5 min ago) so inbound reply triggers engagement
        await svc.share_resonance.record_shared("onebot:40000", now=now_ref[0] - 300)

        # Seed warm pending shares during quiet hours (Owner vs Group A)
        quiet_ts = _ts(1, 0)
        await svc.owner_memory.record(
            source="owner_chat",
            topic="哈苏胶片",
            text="BOISER私密愿望：买一台哈苏500CM胶片相机",
            entities=("哈苏", "胶片"),
            now=quiet_ts - 1000,
        )
        grp_seed = Message(
            platform="onebot",
            bot_id="10000",
            event_id="grp-hist-1",
            user_id="30002",
            conversation_id="40000",
            kind="group",
            text="红石电梯真好用",
            addressed=True,
            created_at=now_ref[0] - 1000,
        )
        await svc.sessions.remember(grp_seed, "红石电梯真好用", "确实超方便！")
        await svc.sessions.dual.snapshot_cold(grp_seed, force=True)
        job_seed = await svc.sessions.dual.claim(grp_seed)
        await svc.sessions.dual.commit(
            grp_seed,
            job_seed,
            Extraction.model_validate(
                {
                    "profiles": [],
                    "chronicles": [
                        {
                            "topic": "红石电梯",
                            "category": "event",
                            "text": "群里讨论过无声红石电梯搭建技巧",
                            "tags": ["红石电梯"],
                            "evidence_seqs": [1],
                        }
                    ],
                }
            ),
        )

        # Create quiet-hours warm pending shares (01:00 -> kept warm, not immediately enqueued)
        await svc.share_resonance.on_public_experience(
            source="bilibili_surf",
            event_type="bili_video_watched",
            title="哈苏500CM胶片实拍",
            summary="用哈苏中画幅胶片拍日落",
            ref="BV1FILM0001",
            novelty=0.72,
            now=quiet_ts,
        )
        await svc.share_resonance.on_public_experience(
            source="bilibili_surf",
            event_type="bili_video_watched",
            title="红石无声电梯教程",
            summary="超紧凑红石电梯设计",
            ref="BV1RED00001",
            novelty=0.7,
            now=quiet_ts,
        )

        # Spy pending_for_context to prove chat turns no longer run the dead per-turn query.
        pending_ctx_calls = 0
        orig_pending_for_context = svc.share_resonance.pending_for_context

        async def spy_pending_for_context(*args, **kwargs):
            nonlocal pending_ctx_calls
            pending_ctx_calls += 1
            return await orig_pending_for_context(*args, **kwargs)

        svc.share_resonance.pending_for_context = spy_pending_for_context  # type: ignore[method-assign]

        # Inbound Group A chat turn at 15:00
        grp_in = Message(
            platform="onebot",
            bot_id="10000",
            event_id="grp-reply-1",
            user_id="30002",
            conversation_id="40000",
            kind="group",
            text="哈哈刚才你分享的太好玩啦！",
            addressed=True,
            created_at=time.time(),
        )
        await svc.handle_message(
            {
                "id": "job-grp-1",
                "kind": "message",
                "scope": store.session_scope(grp_in),
                "subject": store.subject(grp_in),
                "expires": time.time() + 600,
                "payload": grp_in.model_dump(),
            }
        )

        # Engagement credited + battery recovered!
        async with store.lock:
            eng_a = await svc.share_resonance._load_engagement_tx("onebot:40000")
        assert eng_a["streak"] == 1
        assert eng_a["boost"] > 0.0
        assert await svc.world_state.experience.battery(grp_in, now_ref[0]) > 60.0

        # Chat turn payloads no longer query/inject dead `pending_resonance_shares` (P0-1 ①),
        # and Owner's private memory never leaks into Group A's payload.
        gen_calls = [c for c in gw.calls if c[0] == "generate"]
        assert len(gen_calls) == 1
        grp_payload = gen_calls[0][1]
        assert "pending_resonance_shares" not in grp_payload
        assert "BV1FILM0001" not in json.dumps(grp_payload, ensure_ascii=False)
        assert "500CM" not in json.dumps(grp_payload, ensure_ascii=False)

        # Inbound Owner DM turn at 15:01 also skips the dead `pending_for_context` query
        owner_in = Message(
            platform="onebot",
            bot_id="10000",
            event_id="owner-dm-1",
            user_id="20000",
            conversation_id="20000",
            kind="private",
            text="哈基米在干嘛呀",
            addressed=True,
            created_at=time.time(),
        )
        await svc.handle_message(
            {
                "id": "job-owner-1",
                "kind": "message",
                "scope": store.session_scope(owner_in),
                "subject": store.subject(owner_in),
                "expires": time.time() + 600,
                "payload": owner_in.model_dump(),
            }
        )
        owner_gen = [c for c in gw.calls if c[0] == "generate"][-1][1]
        assert "pending_resonance_shares" not in owner_gen
        assert pending_ctx_calls == 0

        # Restore original method and verify pending_for_context API scope isolation directly
        svc.share_resonance.pending_for_context = orig_pending_for_context  # type: ignore[method-assign]
        grp_warm = await svc.share_resonance.pending_for_context("onebot:40000", now=now_ref[0])
        owner_warm = await svc.share_resonance.pending_for_context("owner:20000", now=now_ref[0])
        assert any(p["experience"]["ref"] == "BV1RED00001" for p in grp_warm)
        assert "BV1FILM0001" not in json.dumps(grp_warm, ensure_ascii=False)
        assert any(p["experience"]["ref"] == "BV1FILM0001" for p in owner_warm)

        # Rate-limited semantic maintenance promotes due shares & runs bounded embedding backfill
        maint1 = await svc.run_semantic_maintenance(now_ref[0] + 400)
        assert maint1["promoted"] >= 1
        # Immediate repeat within rate-limit window is a zero-work no-op
        maint2 = await svc.run_semantic_maintenance(now_ref[0] + 410)
        assert maint2 == {
            "promoted": 0,
            "pruned": 0,
            "backfill_sessions": 0,
            "backfill_owner": 0,
            "backfill_cloud": 0,
        }
    finally:
        await svc.stop()


# ---------------------------------------------------------------------------
# 4. Zone 2 owner_memory.sqlite3 encrypted backup, rotation, and Drive sync
# ---------------------------------------------------------------------------


async def test_db_backup_includes_zone2_owner_memory_with_rotation_and_drive(
    settings, store, tmp_path
):
    folder = "backup-folder-zone2"
    roaming = settings.model_copy(
        update={"roaming_enabled": True, "gdrive_roaming_folder_id": folder}
    )
    om = OwnerMemoryStore(roaming, vault=store.vault)
    await om.initialize()
    try:
        await om.record(
            source="owner_chat",
            topic="备份测试",
            text="验证 Zone 2 owner_memory.sqlite3 加密备份与恢复",
            entities=("备份",),
        )
    finally:
        await om.close()

    # Seed an old expired local owner-memory backup to confirm 7-day rotation
    backups_dir = Path(roaming.data_dir) / "backups"
    old_om_file = backups_dir / "hakimi-owner-memory-2026-11-01.sqlite3.gz.enc"

    def _seed_old() -> None:
        backups_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        old_om_file.write_bytes(b"expired-owner-memory-backup")

    await asyncio.to_thread(_seed_old)

    db_marker = store.vault.digest("db-backup", roaming.namespace)
    om_marker = store.vault.digest("owner-memory-backup", roaming.namespace)
    uploaded_names: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/drive/v3/files/{folder}":
            return httpx.Response(
                200,
                json={
                    "id": folder,
                    "mimeType": "application/vnd.google-apps.folder",
                    "driveId": "shared-drive-id",
                    "capabilities": {"canAddChildren": True},
                    "trashed": False,
                },
            )
        if request.method == "GET" and request.url.path == "/drive/v3/files":
            return httpx.Response(200, json={"files": []})
        if request.method == "POST" and str(request.url).startswith(UPLOAD):
            raw = request.content.decode("latin1")
            if "hakimi-owner-memory-" in raw:
                uploaded_names.append("owner_memory")
                return httpx.Response(
                    200,
                    json={
                        "id": "om-20",
                        "name": "hakimi-owner-memory-2026-11-20.sqlite3.gz.enc",
                        "parents": [folder],
                        "mimeType": "application/octet-stream",
                        "appProperties": {DRIVE_OWNER_MEMORY_PROP: om_marker},
                        "trashed": False,
                    },
                )
            uploaded_names.append("main")
            return httpx.Response(
                200,
                json={
                    "id": "main-20",
                    "name": "db-backup-2026-11-20.sqlite3.gz.enc",
                    "parents": [folder],
                    "mimeType": "application/octet-stream",
                    "appProperties": {DRIVE_BACKUP_PROP: db_marker},
                    "trashed": False,
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        drive = FolderDrive(roaming, client, "unused")

        async def _tok():
            return "test-token"

        drive._access_token = _tok
        backup = DatabaseBackup(roaming, store, drive, keep_days=7)
        res = await backup.snapshot_once(now=_ts(12, 0, day=20), upload_drive=True)

    assert sorted(uploaded_names) == ["main", "owner_memory"]
    om_sum = res["owner_memory_backup"]
    assert om_sum is not None
    assert om_sum["drive_uploaded"] is True
    assert om_sum["drive_file_id"] == "om-20"
    assert om_sum["pruned_local"] == ["hakimi-owner-memory-2026-11-01.sqlite3.gz.enc"]

    enc_path = Path(om_sum["path"])

    def _verify_files() -> tuple[bool, bool, int, dict[str, Any]]:
        old_exists = old_om_file.exists()
        new_exists = enc_path.exists()
        mode = stat.S_IMODE(enc_path.stat().st_mode)
        verified_info = verify_encrypted_backup(
            enc_path, roaming.encryption_key.get_secret_value(), work_dir=tmp_path
        )
        return old_exists, new_exists, mode, verified_info

    old_exists, new_exists, mode, verified = await asyncio.to_thread(_verify_files)
    assert not old_exists
    assert new_exists
    assert mode == 0o600
    assert verified["ok"] is True


# ---------------------------------------------------------------------------
# 5. Event resonance filtering, semantic topic_key & bidirectional cancellation
# ---------------------------------------------------------------------------


async def test_public_world_event_resonance_filters_mc_chores_and_builds_semantic_topic_keys(
    settings, store
):
    s = _wire_settings(settings)
    gw = _GatewayWithEmbedder()
    svc = Service(s, store, gw, FakeBili(), FakeSender())
    now_ts = _ts(15, 0)
    svc.world_state.clock = lambda: now_ts
    await svc.world_state.initialize()
    await svc.life_engine.initialize()

    recorded: list[dict[str, Any]] = []

    class _FullSignatureSpy:
        async def on_public_experience(
            self,
            *,
            source: str,
            event_type: str,
            title: str,
            summary: str,
            ref: str = "",
            novelty: float = 0.5,
            now: float | None = None,
            topic_key: str = "",
            source_event_id: str = "",
            ttl_seconds: float | None = None,
        ) -> list[dict[str, Any]]:
            recorded.append(
                {
                    "source": source,
                    "event_type": event_type,
                    "title": title,
                    "summary": summary,
                    "ref": ref,
                    "novelty": novelty,
                    "now": now,
                    "topic_key": topic_key,
                    "source_event_id": source_event_id,
                    "ttl_seconds": ttl_seconds,
                }
            )
            return []

    svc.share_resonance = _FullSignatureSpy()
    try:
        # 1. Routine MC chores (importance != "high") MUST NOT trigger resonance
        for idx, (action_type, summary) in enumerate(
            [
                ("mine", "挖了煤炭 x4"),
                ("hunt", "打了羊拿到羊肉"),
                ("craft", "合成工作台 x1"),
                ("smelt", "烤羊肉 x2"),
            ]
        ):
            await svc.world_state.publish_event(
                "minecraft",
                "mc_goal_completed",
                {"action_type": action_type, "summary": summary},
                importance="normal",
                business_key=f"mc-chore-{idx}",
                now=now_ts + idx,
            )
        if svc.background_tasks:
            await asyncio.gather(*list(svc.background_tasks))
        assert recorded == []

        # 2. High-importance MC milestone, mc_rare_find, Bilibili, song_learned, patrol_summary pass
        ev_rare_1 = await svc.world_state.publish_event(
            "minecraft",
            "mc_rare_find",
            {"block": "minecraft:diamond_ore", "summary": "发现钻石矿 (12,-54,8)"},
            importance="normal",
            business_key="mc-rare-1",
            now=now_ts + 10,
        )
        ev_rare_2 = await svc.world_state.publish_event(
            "minecraft",
            "mc_rare_find",
            {"block": "diamond_ore", "summary": "发现钻石矿 (30,-52,40)"},
            importance="normal",
            business_key="mc-rare-2",
            now=now_ts + 11,
        )
        ev_mc_high = await svc.world_state.publish_event(
            "minecraft",
            "mc_goal_completed",
            {"item": "diamond_pickaxe", "action_type": "craft", "summary": "合成第一把钻石镐"},
            importance="high",
            business_key="mc-high-1",
            now=now_ts + 12,
        )
        ev_mc_title_only = await svc.world_state.publish_event(
            "minecraft",
            "mc_rare_find",
            {"title": "发现远古残骸 (-18, 15, 42)"},
            importance="normal",
            business_key="mc-rare-title-only",
            now=now_ts + 13,
        )
        ev_bili = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {"bvid": "BV1TOPIC0001", "title": "手搓异步引擎实录"},
            business_key="bili-1",
            now=now_ts + 14,
        )
        ev_bili_no_bv = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {"title": "无BV号测试视频"},
            business_key="bili-2",
            now=now_ts + 15,
        )
        ev_song = await svc.world_state.publish_event(
            "song_studio",
            "song_learned",
            {"song_id": "Song_42", "song_title": "青花瓷", "summary": "学会唱青花瓷啦"},
            business_key="song-1",
            now=now_ts + 16,
        )
        ev_patrol = await svc.world_state.publish_event(
            "patrol_diary",
            "patrol_summary",
            {"title": "晚间巡逻小结", "summary": "逛了一圈发现几个有意思的帖子"},
            business_key="patrol-1",
            now=now_ts + 17,
        )
        await asyncio.gather(*list(svc.background_tasks))

        by_ev = {item["source_event_id"]: item for item in recorded}
        assert len(by_ev) == 8

        # Same MC rare find at different coords produces IDENTICAL semantic topic_key
        assert by_ev[ev_rare_1.id]["topic_key"] == "mc:mc_rare_find:diamond_ore"
        assert by_ev[ev_rare_2.id]["topic_key"] == "mc:mc_rare_find:diamond_ore"
        assert by_ev[ev_rare_1.id]["ttl_seconds"] == 24 * 3600.0

        assert by_ev[ev_mc_high.id]["topic_key"] == "mc:mc_goal_completed:diamond_pickaxe"
        assert by_ev[ev_mc_high.id]["ttl_seconds"] == 24 * 3600.0

        assert by_ev[ev_mc_title_only.id]["topic_key"] == "mc:mc_rare_find:发现远古残骸"

        assert by_ev[ev_bili.id]["topic_key"] == "bili:BV1TOPIC0001"
        assert by_ev[ev_bili.id]["ttl_seconds"] == 24 * 3600.0
        assert by_ev[ev_bili_no_bv.id]["topic_key"] == "bili:无bv号测试视频"

        assert by_ev[ev_song.id]["topic_key"] == "song:song_42"
        assert by_ev[ev_song.id]["ttl_seconds"] == 24 * 3600.0

        # Non-MC routine event uses 6h TTL and does NOT leak event_id into topic_key
        assert by_ev[ev_patrol.id]["topic_key"] == "patrol_diary:patrol_summary:晚间巡逻小结"
        assert ev_patrol.id not in by_ev[ev_patrol.id]["topic_key"]
        assert by_ev[ev_patrol.id]["ttl_seconds"] == 6 * 3600.0

        # 3. Legacy signature without new kwargs remains compatible via signature probing
        legacy_calls: list[dict[str, Any]] = []

        class _LegacyResonanceSpy:
            async def on_public_experience(
                self,
                *,
                source: str,
                event_type: str,
                title: str,
                summary: str,
                ref: str = "",
                novelty: float = 0.5,
                now: float | None = None,
            ) -> list[dict[str, Any]]:
                legacy_calls.append({"source": source, "ref": ref, "title": title})
                return []

        svc.share_resonance = _LegacyResonanceSpy()
        await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {"bvid": "BV1LEGACY01", "title": "旧签名兼容测试"},
            business_key="bili-legacy",
            now=now_ts + 20,
        )
        await asyncio.gather(*list(svc.background_tasks))
        assert legacy_calls == [
            {"source": "bilibili_surf", "ref": "BV1LEGACY01", "title": "旧签名兼容测试"}
        ]
    finally:
        await svc.stop()


async def test_social_speak_and_outgoing_bidirectional_news_resonance_cancellation(settings, store):
    from hakimi.modules.actions import ActionCall
    from hakimi.outgoing import apply_receipts, persist_ack
    from hakimi.social_speak import speak_proactive
    from hakimi.world_state import IntentTicketCreate

    s = _wire_settings(settings)
    gw = _GatewayWithEmbedder()
    svc = Service(s, store, gw, FakeBili(), FakeSender())
    now_ts = _ts(15, 0)
    clock_ref = [now_ts]
    svc.world_state.clock = lambda: clock_ref[0]
    svc.life_engine.clock = lambda: clock_ref[0]
    svc.share_resonance.clock = lambda: clock_ref[0]
    await svc.world_state.initialize()
    await svc.life_engine.initialize()
    await svc.proactive.initialize()
    await svc.share_resonance.initialize()

    grp_msg = Message(
        platform="onebot",
        bot_id="10000",
        event_id="grp-ev-1",
        user_id="0",
        conversation_id="40000",
        kind="group",
        text="",
        addressed=True,
        created_at=now_ts,
    )
    owner_msg = Message(
        platform="onebot",
        bot_id="10000",
        event_id="owner-ev-1",
        user_id="20000",
        conversation_id="20000",
        kind="private",
        text="",
        addressed=True,
        created_at=now_ts,
    )

    try:
        # --- Part A: Forward cancellation (social_speak group resonance -> world_news + interest)
        ev_grp = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {"bvid": "BV1FWD00001", "title": "手搓异步引擎实录"},
            business_key="fwd-1",
            now=now_ts,
        )
        assert len(await svc.world_state.experience.news(grp_msg, now_ts)) == 1
        assert (
            "手搓异步引擎"
            in (await svc.world_state.experience.preferences(now_ts))["interest_lingering"]
        )

        # Abstract reply that does NOT mention title/ref verbatim; social_speak must still clear!
        gw.reply = json.dumps({"bubbles": ["刚刷到个超有意思的新玩意，你们肯定会喜欢！"]})
        delivered_ids: list[str] = []
        dismissed_calls: list[dict[str, Any]] = []

        class _BridgeResonanceSpy:
            async def on_public_experience(self, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            async def load_share_for_scope(
                self, share_id: str, expected_scope: str, *, now: float | None = None
            ) -> dict[str, Any] | None:
                if share_id == "share-grp-1" and expected_scope == "onebot:40000":
                    return {
                        "id": share_id,
                        "target_scope": expected_scope,
                        "is_owner": False,
                        "source_event_id": ev_grp.id,
                        "topic_key": "bili:BV1FWD00001",
                        "experience": {
                            "source": "bilibili_surf",
                            "event_type": "bili_video_watched",
                            "title": "手搓异步引擎实录",
                            "summary": "手搓异步引擎实录",
                            "ref": "BV1FWD00001",
                        },
                        "memories": [],
                    }
                if share_id == "share-owner-1" and expected_scope == "owner:20000":
                    return {
                        "id": share_id,
                        "target_scope": expected_scope,
                        "is_owner": True,
                        "source_event_id": ev_owner.id,
                        "topic_key": "bili:BV1OWN00001",
                        "experience": {
                            "source": "bilibili_surf",
                            "event_type": "bili_video_watched",
                            "title": "冰岛极光延迟摄影",
                            "summary": "冰岛极光延迟摄影",
                            "ref": "BV1OWN00001",
                        },
                        "memories": [],
                    }
                return None

            async def mark_delivered(self, share_id: str, *, now: float | None = None) -> bool:
                delivered_ids.append(share_id)
                return True

            async def dismiss_group_shares_for_event(
                self,
                *,
                source_event_id: str = "",
                topic_key: str = "",
                source: str = "",
                ref: str = "",
                title: str = "",
                now: float | None = None,
            ) -> int:
                # Proves outgoing.py exited store.transaction() before calling dismiss (no deadlock)
                async with svc.store.transaction():
                    await svc.store.one("SELECT 1")
                dismissed_calls.append(
                    {
                        "source_event_id": source_event_id,
                        "topic_key": topic_key,
                        "source": source,
                        "ref": ref,
                        "title": title,
                        "now": now,
                    }
                )
                return 1

        ev_owner = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {"bvid": "BV1OWN00001", "title": "冰岛极光延迟摄影"},
            business_key="fwd-owner-1",
            now=now_ts + 1,
        )
        # Re-publish ev_grp-like interest so ev_grp is tested cleanly first:
        # Actually ev_owner is now interest_lingering; let's set interest back to ev_grp for Part A.
        async with store.transaction():
            await store.db.execute(
                "UPDATE world_rhythm SET interest_topic=?, interest_until=? WHERE id=1",
                ("手搓异步引擎实录", now_ts + 9000),
            )

        svc.share_resonance = _BridgeResonanceSpy()

        grp_intent_id = await svc.world_state.enqueue_intent(
            IntentTicketCreate(
                action_name="social.speak",
                action_type="group_share",
                target_scope="onebot:40000",
                target_module="social_presence",
                origin="rule",
                execute_after=now_ts,
                expire_at=now_ts + 1800,
                gate_condition={"resonance_share_id": "share-grp-1"},
            )
        )
        grp_ticket = await svc.world_state.claim(grp_intent_id, now_ts + 2)
        outcome_grp = await speak_proactive(
            svc,
            grp_msg,
            ActionCall(
                args={},
                ticket=grp_ticket,
                now=now_ts + 2,
                still_allowed=lambda: True,
                evidence={},
                desktop_hint="",
            ),
        )
        assert outcome_grp.status == "done"
        assert "share-grp-1" in delivered_ids
        # ev_grp is marked shared and its matching interest_lingering is cleared; ev_owner stays!
        remaining_after_grp = await svc.world_state.experience.news(grp_msg, now_ts + 2)
        assert [n["ref"] for n in remaining_after_grp] == ["BV1OWN00001"]
        assert (await svc.world_state.experience.preferences(now_ts + 2))[
            "interest_lingering"
        ] == ""

        # --- Part B: Owner DM resonance share ALSO marks public world_news & clears interest ---
        async with store.transaction():
            await store.db.execute(
                "UPDATE world_rhythm SET interest_topic=?, interest_until=? WHERE id=1",
                ("冰岛极光延迟摄影", now_ts + 9000),
            )
        gw.reply = json.dumps({"bubbles": ["BOISER 想起你之前聊过的东西啦，快来看看"]})
        owner_intent_id = await svc.world_state.enqueue_intent(
            IntentTicketCreate(
                action_name="social.speak",
                action_type="social_presence_milestone_share",
                target_scope="owner:20000",
                target_module="social_presence",
                origin="rule",
                execute_after=now_ts,
                expire_at=now_ts + 1800,
                gate_condition={"resonance_share_id": "share-owner-1"},
            )
        )
        owner_ticket = await svc.world_state.claim(owner_intent_id, now_ts + 5)
        outcome_owner = await speak_proactive(
            svc,
            owner_msg,
            ActionCall(
                args={},
                ticket=owner_ticket,
                now=now_ts + 5,
                still_allowed=lambda: True,
                evidence={},
                desktop_hint="",
            ),
        )
        assert outcome_owner.status == "done"
        assert "share-owner-1" in delivered_ids
        # Owner DM resonance share marks BV1OWN00001 shared so public groups won't repeat it!
        assert await svc.world_state.experience.news(grp_msg, now_ts + 5) == []
        assert (await svc.world_state.experience.preferences(now_ts + 5))[
            "interest_lingering"
        ] == ""

        # --- Part C: Reverse cancellation (outgoing.apply_receipts -> dismiss_group_shares) ---
        # 1) Group colloquial reply mentioning a fresh public news item triggers reverse dismiss
        ev_rev_grp = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {"bvid": "BV1GRP00002", "title": "冰岛极光延迟摄影全记录"},
            business_key="rev-grp-1",
            now=now_ts + 8,
        )
        clock_ref[0] = now_ts + 10
        grp_reply = {
            "id": "reply-group-rev-1",
            "message": grp_msg.model_dump(),
            "participants": [grp_msg.model_dump()],
        }
        await persist_ack(
            svc,
            grp_reply,
            0,
            "刚看到一个冰岛极光延迟的片子好美呀！",
            {"message_id": "1001"},
            0,
        )
        await apply_receipts(svc, "reply-group-rev-1")
        assert await svc.world_state.experience.news(grp_msg, now_ts + 10) == []
        assert (await svc.world_state.experience.preferences(now_ts + 10))[
            "interest_lingering"
        ] == ""
        assert len(dismissed_calls) == 1
        assert dismissed_calls[0]["source_event_id"] == ev_rev_grp.id
        assert dismissed_calls[0]["source"] == "bilibili_surf"
        assert dismissed_calls[0]["ref"] == "BV1GRP00002"
        assert dismissed_calls[0]["title"] == "冰岛极光延迟摄影全记录"

        # 2) Owner DM reply mentioning a public news item ALSO dismisses pending shares globally!
        ev_owner_dm = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {"bvid": "BV1DM000001", "title": "空洞骑士丝之歌实机演示"},
            business_key="rev-dm-1",
            now=now_ts + 20,
        )
        clock_ref[0] = now_ts + 25
        owner_reply = {
            "id": "reply-owner-rev-1",
            "message": owner_msg.model_dump(),
            "participants": [owner_msg.model_dump()],
        }
        await persist_ack(
            svc,
            owner_reply,
            0,
            "BOISER 我刚看了空洞骑士丝之歌实机演示！",
            {"message_id": "1002"},
            0,
        )
        await apply_receipts(svc, "reply-owner-rev-1")
        assert len(dismissed_calls) == 2
        assert ev_owner_dm.id in {c["source_event_id"] for c in dismissed_calls}
        if svc.background_tasks:
            await asyncio.gather(*list(svc.background_tasks))
    finally:
        await svc.stop()


async def test_real_end_to_end_resonance_top1_race_and_reactive_dismiss(settings, store):
    """Real E2E: Service + ShareResonanceEngine + speak_proactive + outgoing + WorldExperience."""
    from hakimi.modules.actions import ActionCall
    from hakimi.outgoing import apply_receipts, persist_ack
    from hakimi.social_speak import speak_proactive

    s = _wire_settings(settings).model_copy(
        update={
            "onebot_allowed_groups": {"40000", "50000"},
            "group_policies": {
                "onebot:40000": "at_only",
                "onebot:50000": "at_only",
            },
        }
    )
    gw = _GatewayWithEmbedder()
    svc = Service(s, store, gw, FakeBili(), FakeSender())
    now_ts = _ts(15, 0)
    clock_ref = [now_ts]
    svc.world_state.clock = lambda: clock_ref[0]
    svc.life_engine.clock = lambda: clock_ref[0]
    svc.share_resonance.clock = lambda: clock_ref[0]
    qq_mod = svc.modules.get("qq_social")
    if qq_mod is not None:
        qq_mod.connected = lambda: True

    await svc.owner_memory.initialize()
    await svc.world_state.initialize()
    await svc.life_engine.initialize()
    await svc.proactive.initialize()
    await svc.share_resonance.initialize()

    grp_a = Message(
        platform="onebot",
        bot_id="10000",
        event_id="e2e-ga-0",
        user_id="0",
        conversation_id="40000",
        kind="group",
        text="",
        addressed=True,
        created_at=now_ts,
    )
    grp_b = Message(
        platform="onebot",
        bot_id="10000",
        event_id="e2e-gb-0",
        user_id="0",
        conversation_id="50000",
        kind="group",
        text="",
        addressed=True,
        created_at=now_ts,
    )

    def _seed_hot_activity(gid: str, base_ts: float) -> None:
        for i, uid in enumerate(("30001", "30002", "30003")):
            svc.hot.observe(
                Message(
                    platform="onebot",
                    bot_id="10000",
                    event_id=f"hot-{gid}-{int(base_ts)}-{i}",
                    user_id=uid,
                    conversation_id=gid,
                    kind="group",
                    text=f"活跃聊天消息 {i}",
                    addressed=False,
                    created_at=base_ts - 180 + i * 30,
                )
            )

    try:
        _seed_hot_activity("40000", now_ts)
        _seed_hot_activity("50000", now_ts)

        # Seed Owner Zone 2 memory (matches BOTH 丝之歌 and 冰岛极光)
        await svc.owner_memory.record(
            source="owner_chat",
            topic="丝之歌和冰岛极光",
            text="BOISER私密计划：等空洞骑士丝之歌发售顺便去冰岛看极光",
            entities=("丝之歌", "冰岛", "极光"),
            now=now_ts - 600,
        )

        # Seed Group A dual_memory (matches BOTH 丝之歌 and 冰岛极光)
        seed_a = Message(
            platform="onebot",
            bot_id="10000",
            event_id="e2e-seed-a",
            user_id="30001",
            conversation_id="40000",
            kind="group",
            text="群里在聊丝之歌和冰岛极光摄影",
            addressed=True,
            created_at=now_ts - 500,
        )
        await svc.sessions.remember(seed_a, "群里在聊丝之歌和冰岛极光摄影", "我都好感兴趣！")
        await svc.sessions.dual.snapshot_cold(seed_a, force=True)
        job_a = await svc.sessions.dual.claim(seed_a)
        assert await svc.sessions.dual.commit(
            seed_a,
            job_a,
            Extraction.model_validate(
                {
                    "profiles": [],
                    "chronicles": [
                        {
                            "topic": "丝之歌实机演示",
                            "category": "event",
                            "text": "群友一直在期待空洞骑士丝之歌全新实机演示和Boss战",
                            "tags": ["丝之歌", "空洞骑士"],
                            "evidence_seqs": [1],
                        },
                        {
                            "topic": "冰岛极光摄影",
                            "category": "event",
                            "text": "群友聊过冰岛极光延迟摄影的拍摄攻略",
                            "tags": ["冰岛", "极光"],
                            "evidence_seqs": [1],
                        },
                    ],
                }
            ),
        )

        # Seed Group B dual_memory (competes on 丝之歌 ONLY -> tests Top-1 Winner-Takes-All)
        seed_b = Message(
            platform="onebot",
            bot_id="10000",
            event_id="e2e-seed-b",
            user_id="30009",
            conversation_id="50000",
            kind="group",
            text="大家也在等丝之歌",
            addressed=True,
            created_at=now_ts - 500,
        )
        await svc.sessions.remember(seed_b, "大家也在等丝之歌", "期待丝之歌！")
        await svc.sessions.dual.snapshot_cold(seed_b, force=True)
        job_b = await svc.sessions.dual.claim(seed_b)
        assert await svc.sessions.dual.commit(
            seed_b,
            job_b,
            Extraction.model_validate(
                {
                    "profiles": [],
                    "chronicles": [
                        {
                            "topic": "丝之歌讨论",
                            "category": "event",
                            "text": "群里偶尔提起空洞骑士丝之歌什么时候发售",
                            "tags": ["丝之歌"],
                            "evidence_seqs": [1],
                        }
                    ],
                }
            ),
        )

        # --- (a) Real publish_event -> Global Top-1 across audiences + speak_proactive race ---
        ev1 = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {
                "bvid": "BV1E2E00001",
                "title": "空洞骑士丝之歌全新实机演示",
                "summary": "空洞骑士丝之歌最新Boss战实机演示",
            },
            business_key="e2e-ev-1",
            now=now_ts,
        )
        assert svc.background_tasks
        await asyncio.gather(*list(svc.background_tasks))

        rows_ev1 = await store.all(
            "SELECT id, target_scope, is_owner, status, delivered_at FROM pending_shares "
            "WHERE source_event_id=? ORDER BY is_owner DESC, target_scope",
            (ev1.id,),
        )
        # Strictly Top-1 globally across Owner + Group A + Group B!
        assert len(rows_ev1) == 1
        winner_share_id = str(rows_ev1[0]["id"])
        winner_scope = str(rows_ev1[0]["target_scope"])
        winner_is_owner = bool(rows_ev1[0]["is_owner"])
        if winner_is_owner:
            winner_msg = Message(
                platform="onebot",
                bot_id="10000",
                event_id="e2e-own-0",
                user_id="20000",
                conversation_id="20000",
                kind="private",
                text="",
                addressed=True,
                created_at=now_ts,
            )
        else:
            winner_msg = grp_a if winner_scope == "onebot:40000" else grp_b

        # Claim the real enqueued resonance ticket for the single global winner
        ticket_row = await store.one(
            "SELECT id FROM scheduled_intents WHERE target_scope=? AND status='pending' "
            "ORDER BY created_at DESC LIMIT 1",
            (winner_scope,),
        )
        assert ticket_row is not None
        clock_ref[0] = now_ts + 5
        claimed_ticket = await svc.world_state.claim(str(ticket_row["id"]), clock_ref[0])
        assert claimed_ticket is not None

        # Reply mentions the video so deliver_proactive_jit -> apply_receipts -> confirmed_tx ->
        # dismiss_group_shares_for_event fires BEFORE social_speak -> mark_delivered!
        gw.reply = json.dumps({"bubbles": ["刚看到空洞骑士丝之歌的新实机演示太帅啦！"]})
        outcome = await speak_proactive(
            svc,
            winner_msg,
            ActionCall(
                args={},
                ticket=claimed_ticket,
                now=clock_ref[0],
                still_allowed=lambda: True,
                evidence={},
                desktop_hint="",
            ),
        )
        assert outcome.status == "done"

        # Verify winning row (Owner or Group) survived the in-flight race and ended as delivered!
        winner_after = await store.one(
            "SELECT status, delivered_at FROM pending_shares WHERE id=?",
            (winner_share_id,),
        )
        assert winner_after is not None
        assert winner_after["status"] == "delivered"
        assert winner_after["delivered_at"] is not None
        async with store.lock:
            eng_winner = await svc.share_resonance._load_engagement_tx(winner_scope)
        assert eng_winner["last_shared_at"] >= clock_ref[0]

        # Public world_news and interest_lingering are cleared globally
        assert await svc.world_state.experience.news(winner_msg, clock_ref[0]) == []
        assert (await svc.world_state.experience.preferences(clock_ref[0]))[
            "interest_lingering"
        ] == ""

        # --- (b) Reactive group chat mentioning ev2 dismisses warm pending globally ---
        # Seed a quiet-hours public event: Global Top-1 persists ONLY ONE warm pending_shares row
        quiet_ts = _ts(23, 45)
        clock_ref[0] = quiet_ts
        ev2 = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {
                "bvid": "BV1E2E00002",
                "title": "【每日推荐】冰岛极光延迟摄影记录",
                "summary": "用延时摄影记录冰岛绚丽极光",
            },
            business_key="e2e-ev-2",
            now=quiet_ts,
        )
        assert svc.background_tasks
        await asyncio.gather(*list(svc.background_tasks))

        rows_ev2 = await store.all(
            "SELECT id, target_scope, is_owner, status FROM pending_shares WHERE source_event_id=?",
            (ev2.id,),
        )
        assert len(rows_ev2) == 1
        assert rows_ev2[0]["status"] == "pending"
        assert (
            "冰岛极光"
            in (await svc.world_state.experience.preferences(quiet_ts))["interest_lingering"]
        )

        # Ordinary reactive group chat (not jit:) mentions "冰岛极光延迟" colloquially
        clock_ref[0] = quiet_ts + 30
        reactive_reply = {
            "id": "reply-e2e-reactive-1",
            "message": grp_b.model_dump(),
            "participants": [grp_b.model_dump()],
        }
        await persist_ack(
            svc,
            reactive_reply,
            0,
            "刚才顺嘴想到个冰岛极光延迟的片子超震撼！",
            {"message_id": "2001"},
            0,
        )
        await apply_receipts(svc, "reply-e2e-reactive-1")

        # world_news + interest_lingering cleared AND warm pending (Owner or Group) is dismissed!
        assert await svc.world_state.experience.news(grp_a, clock_ref[0]) == []
        assert (await svc.world_state.experience.preferences(clock_ref[0]))[
            "interest_lingering"
        ] == ""
        ev2_after = await store.one(
            "SELECT status FROM pending_shares WHERE id=?", (rows_ev2[0]["id"],)
        )
        assert ev2_after["status"] == "dismissed"
    finally:
        await svc.stop()


async def test_proactive_speak_filters_shared_bili_and_planner_marks_handled_events(
    settings, store
):
    """End-to-end guard: proactive social.speak strips already-shared recent_bili_surfed &
    injects recently_shared_topics; LifeBlockPlanner annotates share_already_handled & hides
    in-flight/shared events from public_unshared_count."""
    from hakimi.modules.actions import ActionCall
    from hakimi.social_speak import speak_proactive
    from hakimi.world_state import IntentTicketCreate

    s = _wire_settings(settings).model_copy(
        update={
            "onebot_allowed_groups": {"40000"},
            "group_policies": {"onebot:40000": "at_only"},
        }
    )
    gw = _GatewayWithEmbedder()
    captured_payloads: list[dict[str, Any]] = []
    orig_gen = gw.generate

    async def _cap_gen(payload, *args, **kwargs):
        captured_payloads.append(dict(payload))
        return await orig_gen(payload, *args, **kwargs)

    gw.generate = _cap_gen  # type: ignore[method-assign]

    svc = Service(s, store, gw, FakeBili(), FakeSender())
    now_ts = _ts(15, 0)
    svc.world_state.clock = lambda: now_ts
    svc.life_engine.clock = lambda: now_ts
    svc.share_resonance.clock = lambda: now_ts
    qq_mod = svc.modules.get("qq_social")
    if qq_mod is not None:
        qq_mod.connected = lambda: True

    await svc.owner_memory.initialize()
    await svc.world_state.initialize()
    await svc.life_engine.initialize()
    await svc.proactive.initialize()
    await svc.share_resonance.initialize()

    try:
        # 1) Publish two Bilibili events: mark Hans Zimmer shared, leave Fresh Video unshared
        ev_zimmer = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {
                "bvid": "BV1Rs13z9ECY",
                "title": "主题曲制作幕后专访:汉斯·季默|星空与工业",
            },
            business_key="zimmer-e2e-1",
            now=now_ts - 600,
        )
        ev_fresh = await svc.world_state.publish_event(
            "bilibili_surf",
            "bili_video_watched",
            {
                "bvid": "BV1FRESH0001",
                "title": "全新的独立游戏设计拆解",
            },
            business_key="fresh-e2e-1",
            now=now_ts - 300,
        )
        if svc.background_tasks:
            await asyncio.gather(*list(svc.background_tasks))

        await svc.world_state.experience.mark_news_shared(
            event_id=ev_zimmer.id,
            source="bilibili_surf",
            ref="BV1Rs13z9ECY",
            title="主题曲制作幕后专访:汉斯·季默|星空与工业",
            now=now_ts - 300,
        )

        # Mock modules.context_data to return BOTH videos in recent_bili_surfed
        async def _fake_ctx_data(*, limit: int, now: float, message: Any = None) -> dict[str, Any]:
            return {
                "recent_bili_surfed": [
                    {"bvid": "BV1Rs13z9ECY", "notes": "汉斯季默访谈"},
                    {"bvid": "BV1FRESH0001", "notes": "独立游戏设计拆解"},
                ]
            }

        svc.modules.context_data = _fake_ctx_data  # type: ignore[method-assign]

        # Planner snapshot annotates ev_zimmer as share_already_handled=True;
        # enqueuing an active ticket for ev_fresh drops public_unshared_count to 0!
        prefs_before = await svc.world_state.experience.preferences(now_ts)
        assert prefs_before["public_unshared_count"] == 1

        fresh_ticket_id = await svc.world_state.enqueue_intent(
            IntentTicketCreate(
                action_name="social.speak",
                action_type="social_presence_milestone_share",
                target_scope="owner:20000",
                target_module="social_presence",
                origin="rule",
                source_event_id=ev_fresh.id,
                execute_after=now_ts + 30,
                expire_at=now_ts + 1800,
            ),
            now=now_ts,
        )
        assert fresh_ticket_id
        prefs_during = await svc.world_state.experience.preferences(now_ts)
        assert prefs_during["public_unshared_count"] == 0

        from datetime import datetime
        from zoneinfo import ZoneInfo

        from hakimi.life_engine import _PlanPreflight

        local_dt = datetime.fromtimestamp(now_ts, ZoneInfo(s.bot_timezone))
        cal = svc.life_engine.planner.calendar(local_dt.date())
        preflight = _PlanPreflight(
            local_dt=local_dt,
            day=local_dt.date().isoformat(),
            calendar=cal,
            morning=False,
            checkpoint=None,
            state={"signal_at": 0.0, "last_signature": "", "last_explore_at": 0.0},
        )
        snap = await svc.life_engine.planner._collect_planning_snapshot(now_ts, preflight)
        by_ev_id = {item["id"]: item for item in snap.planner_payload["unconsumed_events"]}
        assert by_ev_id[ev_zimmer.id].get("share_already_handled") is True
        assert by_ev_id[ev_fresh.id].get("share_already_handled") is True

        # 2) Generic planner social.speak filters BV1Rs13z9ECY out of recent_bili_surfed
        #    and injects recently_shared_topics into jit_proactive_intent!
        grp_msg = Message(
            platform="onebot",
            bot_id="10000",
            event_id="e2e-plan-speak",
            user_id="0",
            conversation_id="40000",
            kind="group",
            text="",
            addressed=True,
            created_at=now_ts,
        )
        plan_tid = await svc.world_state.enqueue_intent(
            IntentTicketCreate(
                action_name="social.speak",
                action_type="speak",
                target_scope="onebot:40000",
                target_module="social_presence",
                origin="planner",
                execute_after=now_ts,
                expire_at=now_ts + 1800,
                intent_note="去群里看看大家在聊什么，顺势自然接话",
            ),
            now=now_ts,
        )
        plan_ticket = await svc.world_state.claim(plan_tid, now_ts)
        gw.reply = json.dumps({"bubbles": ["大家下午好呀，在忙啥呢~"]})
        out = await speak_proactive(
            svc,
            grp_msg,
            ActionCall(
                args={},
                ticket=plan_ticket,
                now=now_ts,
                still_allowed=lambda: True,
                evidence={},
                desktop_hint="",
            ),
        )
        assert out.status == "done"
        assert captured_payloads
        sent_payload = captured_payloads[-1]
        assert [i["bvid"] for i in sent_payload.get("recent_bili_surfed", [])] == ["BV1FRESH0001"]
        jit_sent = sent_payload["jit_proactive_intent"]
        assert any("汉斯" in t for t in jit_sent.get("recently_shared_topics", []))

        # 3) Legacy residual pending_shares row whose world_news is ALREADY shared_at IS NOT NULL
        #    is auto-dismissed by load_share_for_scope() AND skipped/dismissed by pop_due_shares()!
        legacy_sid, _, _, _ = await svc.share_resonance._persist_pending_share(
            target_scope="onebot:40000",
            is_owner=False,
            impulse=0.80,
            novelty=0.62,
            resolved_topic_key=store.vault.digest("share-resonance-topic", "bili:BV1Rs13z9ECY"),
            source_event_id=ev_zimmer.id,
            ttl_seconds=24 * 3600.0,
            experience={
                "source": "bilibili_surf",
                "event_type": "bili_video_watched",
                "title": "主题曲制作幕后专访:汉斯·季默|星空与工业",
                "summary": "汉斯季默专访",
                "ref": "BV1Rs13z9ECY",
            },
            memories=[],
            now=now_ts,
        )
        assert (
            await svc.share_resonance.load_share_for_scope(legacy_sid, "onebot:40000", now=now_ts)
            is None
        )
        legacy_row = await store.one("SELECT status FROM pending_shares WHERE id=?", (legacy_sid,))
        assert legacy_row is not None and legacy_row["status"] == "dismissed"
    finally:
        await svc.stop()
