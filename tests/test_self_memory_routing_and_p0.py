"""Tests for Zone S Self HTTP client, P0 bug fixes, and P1 four-zone memory routing."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from hakimi import dual_memory
from hakimi.config import Settings
from hakimi.dual_memory import VALID_CATEGORIES, VALID_SLOTS, Extraction
from hakimi.memory_client import MemoryServiceClient, ZoneSSelfClient
from hakimi.memory_hub import (
    MemoryHub,
    _dedupe_recall_entries,
    _prune_duplicate_dual_chronicles,
)
from hakimi.models import Message
from hakimi.owner_memory import OwnerMemoryStore
from hakimi.security import configured_secrets, redact_secrets
from hakimi.service import Service
from hakimi.session_manager import SessionManager
from tests.fakes import FakeBili, FakeGateway, FakeSender
from tests.test_admin import TOKEN as ADMIN_TOKEN

OWNER_TOK = "tok_surf_owner_secret_9876543210"
SELF_TOK = "tok_surf_self_secret_4444444444"
SESSION_TOK = "tok_surf_session_secret_1234567890"
WORLD_TOK = "tok_surf_world_secret_5555555555"


def _four_zone_settings(settings: Settings, **extra: Any) -> Settings:
    return settings.model_copy(
        update={
            "admin_token": SecretStr(ADMIN_TOKEN),
            "owner_qq_id": "20000",
            "onebot_owner_ids": {"20000"},
            "onebot_allowed_users": {"30000"},
            "onebot_allowed_groups": {"40000"},
            "memory_service_url": "http://hakimi-memory:12150",
            "memory_owner_token": SecretStr(OWNER_TOK),
            "memory_self_token": SecretStr(SELF_TOK),
            "memory_session_token": SecretStr(SESSION_TOK),
            "memory_world_token": SecretStr(WORLD_TOK),
            **extra,
        }
    )


def _msg(
    *,
    user_id: str = "20000",
    kind: str = "private",
    conv_id: str | None = None,
    text: str = "你好",
    event_id: str = "ev-1",
    platform: str = "onebot",
    bot_id: str = "10000",
) -> Message:
    return Message(
        platform=platform,
        bot_id=bot_id,
        user_id=user_id,
        kind=kind,
        conversation_id=(
            conv_id if conv_id is not None else (user_id if kind == "private" else "40000")
        ),
        event_id=event_id,
        text=text,
        addressed=True,
        created_at=1_796_700_000.0,
    )


class _FourZoneMockServer:
    """In-memory mock of hakimi-memory verifying 4-zone token isolation and exact contracts."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.world_recall_error: int = 0
        self.session_context_facts: list[dict[str, Any]] = []
        self.self_recall_items: list[dict[str, Any]] = []
        self.public_experience_items: list[dict[str, Any]] = []
        self.dual_chronicle_recall: list[str] = []
        self.owner_facts: list[dict[str, Any]] = []
        self.self_experiences: list[dict[str, Any]] = []

    def _auth_zone(self, req: httpx.Request) -> str | None:
        auth = req.headers.get("authorization", "")
        if auth == f"Bearer {OWNER_TOK}":
            return "owner"
        if auth == f"Bearer {SELF_TOK}":
            return "self"
        if auth == f"Bearer {SESSION_TOK}":
            return "session"
        if auth == f"Bearer {WORLD_TOK}":
            return "world"
        return None

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        zone = self._auth_zone(req)
        raw_body = req.content.decode("utf-8") if req.content else ""
        body = json.loads(raw_body) if raw_body else None
        self.calls.append(
            {
                "method": req.method,
                "path": path,
                "query": dict(req.url.params),
                "zone": zone,
                "body": body,
            }
        )
        if zone is None:
            return httpx.Response(401, json={"error": {"code": "invalid_token", "message": "bad"}})

        if path == "/v1/self/status":
            if zone not in {"self", "owner"}:
                return httpx.Response(403, json={"error": {"code": "zone_forbidden"}})
            return httpx.Response(
                200,
                json={"status": "ok", "zone": zone, "self_facts_count": len(self.self_experiences)},
            )

        if path == "/v1/self/experiences":
            if zone not in {"self", "owner"}:
                return httpx.Response(403, json={"error": {"code": "zone_forbidden"}})
            assert isinstance(body, dict)
            self.self_experiences.append(body)
            lin = body.get("lineage_id") or f"lin_srv_{len(self.self_experiences)}"
            tier = (
                "self_social"
                if (body.get("participants") or body.get("chat_highlights"))
                else body.get("visibility_tier", "self_personal")
            )
            pub_ok = bool(
                body.get("project_to_public")
                and body.get("public_summary")
                and not body.get("tainted_by_owner")
            )
            return httpx.Response(
                200,
                json={
                    "event_id": f"se_{len(self.self_experiences)}",
                    "fact_id": f"sf_{len(self.self_experiences)}",
                    "lineage_id": lin,
                    "effective_tier": tier,
                    "domain_scope": body.get("domain_scope", ""),
                    "public_projected": pub_ok,
                    "public_experience_id": f"pe_{len(self.self_experiences)}" if pub_ok else None,
                    "public_reject_reason": None if pub_ok else "skipped",
                },
            )

        if path == "/v1/self/recall":
            if zone not in {"self", "owner"}:
                return httpx.Response(403, json={"error": {"code": "zone_forbidden"}})
            return httpx.Response(200, json={"items": list(self.self_recall_items)})

        if path == "/v1/world/experiences/recall":
            if zone not in {"world", "self", "owner"}:
                return httpx.Response(403, json={"error": {"code": "zone_forbidden"}})
            if self.world_recall_error:
                return httpx.Response(
                    self.world_recall_error,
                    json={"error": {"code": "store_busy", "message": "temporary"}},
                )
            return httpx.Response(200, json={"items": list(self.public_experience_items)})

        if path == "/v1/session-context":
            if zone != "owner":
                return httpx.Response(403, json={"error": {"code": "zone_forbidden"}})
            return httpx.Response(
                200,
                json={
                    "notebook": "永恒契约：永远记住彼此",
                    "recent": [],
                    "resonance": [],
                    "recalled_facts": list(self.session_context_facts),
                },
            )

        if path == "/v1/recall":
            if zone != "owner":
                return httpx.Response(403, json={"error": {"code": "zone_forbidden"}})
            return httpx.Response(200, json={"items": list(self.session_context_facts)})

        if path == "/v1/facts":
            if zone != "owner":
                return httpx.Response(403, json={"error": {"code": "zone_forbidden"}})
            assert isinstance(body, dict)
            self.owner_facts.append(body)
            return httpx.Response(200, json={"id": f"om_{len(self.owner_facts)}"})

        if path.startswith("/v1/sessions/") and path.endswith("/prefetch"):
            if zone != "session":
                return httpx.Response(403, json={"error": {"code": "zone_forbidden"}})
            allow_prof = (
                bool(body.get("allow_dual_profile", True)) if isinstance(body, dict) else True
            )
            resp: dict[str, Any] = {
                "enabled": True,
                "speaker_profile": {"alias": "阿明"} if allow_prof else {},
                "chronicle_recall": list(self.dual_chronicle_recall),
            }
            if allow_prof:
                resp["mentioned_profiles"] = {"30001": {"alias": "小红"}}
            return httpx.Response(200, json=resp)

        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})


def test_config_self_token_env_aliases_domain_scope_and_redaction(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_kwargs = {
        "gemini_api_key": settings.gemini_api_key,
        "encryption_key": settings.encryption_key,
        "data_dir": settings.data_dir,
    }
    monkeypatch.setenv("HAKIMI_TOKEN_SURF_SELF", SELF_TOK)
    monkeypatch.setenv("HAKIMI_MC_MEMORY_DOMAIN_SCOPE", "minecraft:server:survival_2")
    s_env = Settings(**base_kwargs)
    assert s_env.memory_self_token.get_secret_value() == SELF_TOK
    assert s_env.mc_memory_domain_scope == "minecraft:server:survival_2"
    assert SELF_TOK in configured_secrets(s_env)
    assert SELF_TOK not in redact_secrets(f"leak={SELF_TOK}", s_env)

    monkeypatch.delenv("HAKIMI_TOKEN_SURF_SELF", raising=False)
    monkeypatch.setenv("HAKIMI_MEMORY_SELF_TOKEN", "tok_alt_self_1234567890")
    monkeypatch.setenv("HAKIMI_MC_MEMORY_DOMAIN_SCOPE", "   ")
    s_alt = Settings(**base_kwargs)
    assert s_alt.memory_self_token.get_secret_value() == "tok_alt_self_1234567890"
    assert s_alt.mc_memory_domain_scope == "minecraft:server:main"
    assert "tok_alt_self_1234567890" in configured_secrets(s_alt)

    # model_copy must keep secret redaction synchronized without mutating original
    copied = settings.model_copy(update={"memory_self_token": SecretStr(SELF_TOK)})
    assert SELF_TOK in configured_secrets(copied)
    assert SELF_TOK not in configured_secrets(settings)


async def test_zone_s_self_client_physical_isolation_and_endpoints(settings: Settings) -> None:
    server = _FourZoneMockServer()
    server.self_recall_items = [
        {"id": "sf_1", "source": "minecraft", "topic": "挖矿", "text": "在主服挖到第一颗钻石"}
    ]
    server.public_experience_items = [
        {"id": "pe_1", "source": "minecraft", "summary": "最近在方块世界搭了一座灯塔"}
    ]
    s = _four_zone_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    try:
        assert mc.self_enabled is True
        self_client = mc.self_client()
        assert isinstance(self_client, ZoneSSelfClient)
        assert self_client.zone == "self"
        # ZoneSSelfClient physically holds ONLY self_token, NEVER owner_token
        assert self_client._http._token == SELF_TOK
        assert OWNER_TOK not in repr(self_client._http._token)
        assert mc.diagnostics()["zones"]["self"] == {"configured": True}

        st = await self_client.status()
        assert st["zone"] == "self"

        rec = await self_client.record_experience(
            source="minecraft",
            topic="MC游玩:灯塔",
            text="和Steve一起造了灯塔",
            domain_scope="minecraft:server:main",
            participants=["Steve"],
            public_summary="今天在方块世界建了一座海边灯塔",
            dedupe_key="mc-daily-1",
            now=1_796_700_000.0,
        )
        assert rec["fact_id"] == "sf_1"
        assert rec["effective_tier"] == "self_social"
        assert rec["public_projected"] is True

        recalled = await self_client.recall(
            "钻石", caller_domain="minecraft:server:main", include_all_domains=False, limit=4
        )
        assert len(recalled) == 1 and recalled[0]["id"] == "sf_1"

        owner_client = mc.owner_client(system_trusted=True)
        assert owner_client is not None
        owner_self = await owner_client.recall_self("钻石", limit=4)
        assert len(owner_self) == 1
        last_self_call = [c for c in server.calls if c["path"] == "/v1/self/recall"][-1]
        assert last_self_call["zone"] == "owner"
        assert last_self_call["body"]["include_all_domains"] is True

        world_client = mc.world_client()
        assert world_client is not None
        pub_items = await world_client.recall_public_experiences("灯塔", limit=3)
        assert len(pub_items) == 1 and "灯塔" in pub_items[0]["summary"]
        world_call = [c for c in server.calls if c["path"] == "/v1/world/experiences/recall"][-1]
        assert world_call["zone"] == "world"
    finally:
        await mc.close()


async def test_p0_allow_dual_profile_blocks_speaker_and_mentioned_profiles_local_and_remote(
    settings: Settings, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Local SQLite DualMemory.prefetch skips BOTH speaker_profile and mentioned_profiles
    sessions = SessionManager(settings, store)
    group_msg = _msg(user_id="30000", kind="group", conv_id="40000", text="聊聊群友")
    await sessions.remember(group_msg, "大家好", "你好呀")
    now = time.time()
    async with sessions.database(group_msg, preserve_history=True) as (db, key):
        await db.execute(
            "INSERT INTO member_profiles("
            "member_id,slot,payload,expires,locked,deleted,updated,source_id"
            ") VALUES ('30000','alias',?,0,0,0,?,'s1')",
            (sessions.vault.seal(key + ":p:30000:alias", {"text": "阿明"}), now),
        )
        await db.execute(
            "INSERT INTO member_profiles("
            "member_id,slot,payload,expires,locked,deleted,updated,source_id"
            ") VALUES ('30001','alias',?,0,0,0,?,'s1')",
            (sessions.vault.seal(key + ":p:30001:alias", {"text": "小红"}), now),
        )
    assert await sessions.dual.record_chronicle(
        group_msg, topic="群聊活动", text="大家约定周末去公园野餐", category="event", tags=["野餐"]
    )

    opened_contexts: list[str] = []
    orig_open = sessions.vault.open

    def spy_open(ctx: str, token: bytes) -> Any:
        opened_contexts.append(ctx)
        return orig_open(ctx, token)

    monkeypatch.setattr(sessions.vault, "open", spy_open)

    blocked = await sessions.dual.prefetch(
        group_msg,
        "野餐",
        recall=True,
        related_user_ids=("30001",),
        allow_dual_profile=False,
    )
    assert blocked["speaker_profile"] == {}
    assert "mentioned_profiles" not in blocked
    assert any("野餐" in item for item in blocked["chronicle_recall"])
    # Physically skipped decrypting both speaker and mentioned member_profiles
    assert not any(":p:" in ctx for ctx in opened_contexts)

    allowed = await sessions.dual.prefetch(
        group_msg,
        "野餐",
        recall=True,
        related_user_ids=("30001",),
        allow_dual_profile=True,
    )
    assert allowed["speaker_profile"] == {"alias": "阿明"}
    assert allowed["mentioned_profiles"] == {"30001": {"alias": "小红"}}

    # 2. Remote Zone1SessionClient & MemoryHub forward allow_dual_profile=False & strip mentions
    server = _FourZoneMockServer()
    server.dual_chronicle_recall = ["大家约定周末去公园野餐"]
    s = _four_zone_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender(), memory_client=mc)
    hub = MemoryHub(s, svc, memory_client=mc)
    try:
        ctx = await hub.recall_context(
            group_msg,
            "野餐",
            mode="chat",
            recall=True,
            related_user_ids=("30001",),
            allow_dual_profile=False,
        )
        dual_data = ctx["dual_memory_data"]
        assert "speaker_profile" not in dual_data
        assert "member_profiles" not in dual_data
        assert "mentioned_profiles" not in dual_data
        assert dual_data["chronicle_recall"] == ["大家约定周末去公园野餐"]
        pref_call = [c for c in server.calls if c["path"].endswith("/prefetch")][-1]
        assert pref_call["body"]["allow_dual_profile"] is False
    finally:
        await hub.close()
        await mc.close()


async def test_p0_local_512_capacity_auto_archives_slots_categories_and_protects_evidence(
    settings: Settings, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dual_memory, "MAX_ENTRIES", 3)
    assert "relationship" in VALID_SLOTS
    assert {"milestone", "habit"}.issubset(VALID_CATEGORIES)

    sessions = SessionManager(settings, store)
    msg = _msg(user_id="30000", kind="group", conv_id="40000", text="群聊测试")
    await sessions.remember(msg, "今天立个flag", "好呀")
    base_ts = time.time() - 1000.0

    # Fill active chronicles to MAX_ENTRIES (3) with distinct heats
    assert await sessions.dual.record_chronicle(
        msg, topic="低热度旧梗", text="最早的一个普通事件", category="event", created_at=base_ts
    )
    assert await sessions.dual.record_chronicle(
        msg,
        topic="群里程碑",
        text="建群一周年大家一起合影",
        category="milestone",
        created_at=base_ts + 10,
    )
    assert await sessions.dual.record_chronicle(
        msg,
        topic="群日常习惯",
        text="每晚十点准时打卡喝水",
        category="habit",
        created_at=base_ts + 20,
    )
    # Bump heat on milestone & habit and add 2 soft-deleted tombstones (must NOT count against cap!)
    async with sessions.database(msg, preserve_history=True) as (db, key):
        id_low = sessions.vault.digest("chronicle-topic", key, "event", "低热度旧梗")[:24]
        id_mile = sessions.vault.digest("chronicle-topic", key, "milestone", "群里程碑")[:24]
        id_habit = sessions.vault.digest("chronicle-topic", key, "habit", "群日常习惯")[:24]
        await db.execute("UPDATE chronicle_events SET heat=5 WHERE id=?", (id_mile,))
        await db.execute("UPDATE chronicle_events SET heat=9 WHERE id=?", (id_habit,))
        for idx in range(2):
            await db.execute(
                "INSERT INTO chronicle_events("
                "id,payload,vector,heat,created,updated,locked,deleted,source_id,archived"
                ") VALUES (?,?,?,1,?,?,0,1,'tomb',0)",
                (
                    f"dead-{idx}",
                    sessions.vault.seal(key + f":e:dead-{idx}", {"topic": f"d{idx}", "text": ""}),
                    dual_memory.seal_vector_blob(
                        sessions.vault, key + f":v:dead-{idx}", dual_memory.vector("dead")
                    ),
                    base_ts - 100,
                    base_ts - 100,
                ),
            )

    # 4th chronicle via record_chronicle must not be dropped; lowest-heat unlocked auto-archives
    assert await sessions.dual.record_chronicle(
        msg,
        topic="新事件4",
        text="大家一起组队打过了高难副本",
        category="event",
        created_at=base_ts + 30,
    )
    async with sessions.database(msg, preserve_history=True, readonly=True) as (db, _):
        async with db.execute("SELECT id, archived FROM chronicle_events WHERE deleted=0") as cur:
            status_by_id = dict(await cur.fetchall())
    assert status_by_id[id_low] == 1
    assert sum(1 for arch in status_by_id.values() if arch == 0) == 3

    # Active view hides archived; include_archived=True reveals it; hot prefetch skips archived
    hot_view = await sessions.dual.view(msg)
    assert len([e for e in hot_view["entries"] if not e["deleted"]]) == 3
    all_view = await sessions.dual.view(msg, include_archived=True)
    archived_entry = next(e for e in all_view["entries"] if e["id"] == f"e:{id_low}")
    assert archived_entry["archived"] is True

    # edit_many supports unarchive & archive cleanly
    unarch_res = await sessions.dual.edit_many(
        msg,
        [{"id": f"e:{id_low}", "action": "unarchive"}],
        all_view["version"],
    )
    assert unarch_res["status"] == "saved"
    re_arch_res = await sessions.dual.edit_many(
        msg,
        [{"id": f"e:{id_low}", "action": "archive"}],
        unarch_res["version"],
    )
    assert re_arch_res["status"] == "saved"

    hot_pre = await sessions.dual.prefetch(msg, "最早的一个普通事件", recall=True)
    assert not any("最早的一个普通事件" in txt for txt in hot_pre["chronicle_recall"])

    # 5th chronicle + relationship profile via commit() must also auto-archive instead of dropping
    async with sessions.database(msg, preserve_history=True) as (db, key):
        await db.execute(
            "INSERT INTO recent_messages(payload, expires) VALUES (?, ?)",
            (
                sessions.vault.seal(
                    key,
                    {
                        "role": "user",
                        "user_id": "30000",
                        "speaker": "阿明",
                        "text": "我是群里的老朋友，大家都叫我班长",
                        "event_id": "ev-rel-1",
                    },
                ),
                time.time() + 86400,
            ),
        )
    slice_id = await sessions.dual.snapshot_cold(msg, force=True)
    assert slice_id is not None
    job = await sessions.dual.claim(msg)
    assert job is not None
    rel_seq = next(r["seq"] for r in job["messages"] if "老朋友" in r.get("text", ""))
    ext = Extraction.model_validate(
        {
            "profiles": [
                {
                    "member_id": "30000",
                    "slot": "relationship",
                    "text": "群里的老朋友，常被大家叫班长",
                    "evidence_seq": rel_seq,
                    "quote": "我是群里的老朋友",
                    "basis": "self_report",
                    "valid_days": 0,
                }
            ],
            "chronicles": [
                {
                    "topic": "新事件5",
                    "category": "milestone",
                    "text": "大家约定明年夏天一起去海边露营",
                    "tags": ["露营"],
                    "evidence_seqs": [rel_seq],
                }
            ],
        }
    )
    assert await sessions.dual.commit(msg, job, ext) is True

    # Verify relationship profile + milestone committed, and evidence slice is protected on prune
    post_view = await sessions.dual.view(msg)
    assert any(e["kind"] == "profile" and e["slot"] == "relationship" for e in post_view["entries"])
    assert any(e.get("topic") == "新事件5" for e in post_view["entries"])

    future_ts = time.time() + 90 * 86400.0
    async with sessions.database(msg, preserve_history=True) as (db, key):
        # Insert an unreferenced old done slice; advance prune clock 90 days forward so both
        # slice_id (evidence-referenced) and unreferenced-old are past cold_slice_days=60.
        await db.execute(
            "INSERT INTO cold_history_slices "
            "VALUES ('unreferenced-old', ?, 0, 900, 901, 'fold', ?)",
            (sessions.vault.seal(key + ":cold:unreferenced-old", []), time.time()),
        )
        await db.execute(
            "INSERT INTO memory_slice_jobs(id,status) VALUES ('unreferenced-old','done')"
        )
        prune_res = await sessions.dual.prune_in_db(db, key, future_ts, cold_slice_days=60)
        assert prune_res["cold_history_slices"] == 1
        async with db.execute("SELECT id FROM cold_history_slices") as cur:
            remaining_slices = {r[0] for r in await cur.fetchall()}
        assert slice_id in remaining_slices
        assert "unreferenced-old" not in remaining_slices


async def test_p0_and_p1_audience_partitioned_recall_dedup_and_no_wasted_rpc(
    settings: Settings, store
) -> None:
    server = _FourZoneMockServer()
    server.session_context_facts = [
        {
            "id": "z2_1",
            "source": "owner_memory",
            "date": "2026-12-18",
            "topic": "MC灯塔约定",
            "text": "BOISER提醒我去主服把海边灯塔修完",
            "lineage_id": "lin_lighthouse_1",
        },
        {
            "id": "z2_2",
            "source": "owner_memory",
            "date": "2026-12-17",
            "topic": "论文进度",
            "text": "开题报告第三章已经定稿",
        },
    ]
    server.self_recall_items = [
        {
            "id": "sf_1",
            "source": "minecraft",
            "date": "2026-12-18",
            "topic": "MC游玩:建灯塔",
            "text": "和Steve一起在主服把灯塔顶层封顶了",
            "lineage_id": "lin_lighthouse_1",
        },
        {
            "id": "sf_2",
            "source": "minecraft",
            "date": "2026-12-19",
            "topic": "MC游玩:挖矿",
            "text": "在深层矿洞挖到了第一颗钻石并做了钻石镐",
            "lineage_id": "lin_diamond_2",
        },
    ]
    server.public_experience_items = [
        {
            "id": "pe_1",
            "source": "minecraft",
            "summary": "最近在方块世界建了一座海边灯塔，还挖到钻石了",
        },
        {
            "id": "pe_leak",
            "source": "minecraft",
            "summary": f"不应泄露的密钥 {SELF_TOK}",
        },
    ]
    server.dual_chronicle_recall = [
        "在深层矿洞挖到了第一颗钻石并做了钻石镐",  # duplicate of Self sf_2 -> must be pruned!
        "群聊里约好周五一起看动画",  # distinct -> must be kept!
    ]

    s = _four_zone_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender(), memory_client=mc)
    hub = MemoryHub(s, svc, memory_client=mc)
    owner_dm = _msg(user_id="20000", kind="private", conv_id="20000", text="最近MC玩得怎么样")
    group_msg = _msg(user_id="30000", kind="group", conv_id="40000", text="哈基米最近玩MC吗")
    friend_msg = _msg(user_id="30000", kind="private", conv_id="30000", text="你最近建灯塔了吗")

    try:
        # 1. Owner Private chat: Zone 2 + Self merged by lineage_id; 0 /v1/recall; 0 Zone 0.
        server.calls.clear()
        owner_ctx = await hub.recall_context(owner_dm, "MC灯塔 钻石", mode="chat", recall=True)
        paths = [c["path"] for c in server.calls]
        assert "/v1/recall" not in paths  # P0-2: dead 3rd RPC eliminated!
        assert "/v1/world/experiences/recall" not in paths  # Owner private NEVER queries Zone 0!
        assert "/v1/session-context" in paths
        self_calls = [c for c in server.calls if c["path"] == "/v1/self/recall"]
        assert len(self_calls) == 1
        assert self_calls[0]["zone"] == "owner"
        assert self_calls[0]["body"]["include_all_domains"] is True

        recalled = owner_ctx["owner_recalled_memories"]
        # lin_lighthouse_1 merged into 1 entry instead of 2!
        lighthouse_items = [x for x in recalled if x.get("lineage_id") == "lin_lighthouse_1"]
        assert len(lighthouse_items) == 1
        assert "BOISER提醒我去主服把海边灯塔修完" in lighthouse_items[0]["excerpt"]
        assert "和Steve一起在主服把灯塔顶层封顶了" in lighthouse_items[0]["excerpt"]
        # Standalone Self entry has source="self" badge
        diamond_item = next(x for x in recalled if x.get("lineage_id") == "lin_diamond_2")
        assert diamond_item["source"] == "self"
        # Duplicate MC chronicle stripped from dual_memory_data["chronicle_recall"].
        assert owner_ctx["dual_memory_data"]["chronicle_recall"] == ["群聊里约好周五一起看动画"]

        # 2. Group & Friend chat: ONLY Zone 1 + Zone 0 public_self_recall (0 Self, 0 Zone 2).
        for non_owner_msg in (group_msg, friend_msg):
            server.calls.clear()
            pub_ctx = await hub.recall_context(non_owner_msg, "MC灯塔", mode="chat", recall=True)
            pub_paths = [c["path"] for c in server.calls]
            assert "/v1/world/experiences/recall" in pub_paths
            assert "/v1/self/recall" not in pub_paths
            assert "/v1/session-context" not in pub_paths
            assert "/v1/recall" not in pub_paths
            assert "owner_recalled_memories" not in pub_ctx
            assert "owner_core_memory" not in pub_ctx
            pub_self = pub_ctx["dual_memory_data"]["public_self_recall"]
            assert len(pub_self) == 1
            assert "海边灯塔" in pub_self[0]
            assert SELF_TOK not in json.dumps(pub_ctx, ensure_ascii=False)

        # Transient Zone 0 failure degrades gracefully without raising
        server.world_recall_error = 503
        degraded_ctx = await hub.recall_context(group_msg, "MC灯塔", mode="chat", recall=True)
        assert "public_self_recall" not in degraded_ctx.get("dual_memory_data", {})
        server.world_recall_error = 0

        # 3. Owner voice / screen / planner recall Zone 2 + Self (never Zone 0!)
        server.calls.clear()
        voice_ctx = await hub.recall_context(owner_dm, "灯塔", mode="voice")
        assert "/v1/world/experiences/recall" not in [c["path"] for c in server.calls]
        assert any(m.get("source") == "self" for m in voice_ctx["owner_memories"])

        server.calls.clear()
        screen_ctx = await hub.recall_context(owner_dm, "灯塔", mode="screen")
        assert "/v1/world/experiences/recall" not in [c["path"] for c in server.calls]
        assert any(m.get("source") == "self" for m in screen_ctx["owner_memories"])

        # Seed owner session so planner mode is enabled and recalls Zone 2 + Self (never Zone 0)
        await svc.sessions.remember(owner_dm, "今晚去MC修灯塔", "好呀，一起去")
        server.calls.clear()
        planner_ctx = await hub.recall_context(None, "灯塔", mode="planner")
        assert "/v1/world/experiences/recall" not in [c["path"] for c in server.calls]
        assert any(m.get("source") == "self" for m in planner_ctx["owner_memories"])

        # 4. Autonomous domain-scoped recall_self_memories enforces include_all_domains=False.
        server.calls.clear()
        mc_items = await hub.recall_self_memories(
            domain_scope="minecraft:server:main", query="钻石", limit=4
        )
        assert len(mc_items) == 2
        auto_call = [c for c in server.calls if c["path"] == "/v1/self/recall"][-1]
        assert auto_call["zone"] == "self"
        assert auto_call["body"]["include_all_domains"] is False
        assert auto_call["body"]["caller_domain"] == "minecraft:server:main"
    finally:
        await hub.close()
        await mc.close()


async def test_recall_self_memories_fallback_owner_enforces_domain_scope(
    settings: Settings, store
) -> None:
    server = _FourZoneMockServer()
    server.self_recall_items = [
        {"id": "sf_fb", "source": "minecraft", "topic": "矿洞", "text": "记得带火把"}
    ]
    # Only owner_token configured (no self_token)
    s = _four_zone_settings(settings, memory_self_token=SecretStr(""))
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender(), memory_client=mc)
    hub = MemoryHub(s, svc, memory_client=mc)
    try:
        assert mc.self_enabled is False
        items = await hub.recall_self_memories(
            domain_scope="minecraft:server:main", query="火把", limit=3
        )
        assert len(items) == 1 and items[0]["id"] == "sf_fb"
        call = [c for c in server.calls if c["path"] == "/v1/self/recall"][-1]
        assert call["zone"] == "owner"
        assert call["body"]["include_all_domains"] is False
        assert call["body"]["caller_domain"] == "minecraft:server:main"
    finally:
        await hub.close()
        await mc.close()


async def test_p1_record_self_experience_and_no_zone1_chronicle_pollution(
    settings: Settings, store
) -> None:
    server = _FourZoneMockServer()
    s = _four_zone_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender(), memory_client=mc)
    om = OwnerMemoryStore(s, vault=store.vault, remote_client=mc.owner_client(system_trusted=True))
    hub = MemoryHub(s, svc, owner_memory=om, memory_client=mc)
    owner_dm = _msg(user_id="20000", kind="private", conv_id="20000", text="私聊")

    try:
        # 1. Autonomous MC Self experience -> writes to /v1/self/experiences, NEVER Owner Zone 1!
        res = await hub.record_self_experience(
            "minecraft",
            "MC游玩:建造灯塔",
            "和Steve一起在主服搭了海边灯塔",
            domain_scope="minecraft:server:main",
            participants=["Steve"],
            chat_highlights=["Steve: 差一点石砖"],
            public_summary="今天在方块世界搭起了一座海边灯塔",
            project_to_public=True,
            dedupe_key="mc-2026-12-19",
            write_recap=True,
            recap_platform="minecraft",
        )
        assert res["recorded"] is True
        assert res["chronicle_written"] is False
        assert res["effective_tier"] == "self_social"
        assert res["public_projected"] is True
        assert not any(c["path"].endswith("/chronicles") for c in server.calls)
        assert not svc.sessions.path(owner_dm).exists()
        assert len(server.self_experiences) == 1
        assert server.self_experiences[0]["participants"] == ["Steve"]
        assert server.self_experiences[0]["public_summary"] == "今天在方块世界搭起了一座海边灯塔"
        assert any(
            r["platform"] == "minecraft" for r in svc.identity.owner_other_surface_recent("onebot")
        )

        # 2. tainted_by_owner=True -> forces project_to_public=False AND writes linked Zone 2 fact!
        tainted_res = await hub.record_self_experience(
            "minecraft",
            "MC游玩:帮BOISER修塔",
            "按BOISER私聊要求把灯塔修成了紫色屋顶",
            domain_scope="minecraft:server:main",
            public_summary="这段绝不能投射到公开世界",
            project_to_public=True,
            tainted_by_owner=True,
            dedupe_key="mc-tainted-1",
        )
        assert tainted_res["recorded"] is True
        assert tainted_res["public_projected"] is False
        assert tainted_res["owner_memory_id"] == "om_1"
        assert tainted_res["lineage_id"]
        assert server.self_experiences[-1]["tainted_by_owner"] is True
        assert server.self_experiences[-1]["project_to_public"] is False
        assert server.self_experiences[-1]["public_summary"] is None
        assert server.self_experiences[-1]["lineage_id"] == tainted_res["lineage_id"]
        assert len(server.owner_facts) == 1
        assert any(tainted_res["lineage_id"] in tag for tag in server.owner_facts[0]["tags"])
        assert not any(c["path"].endswith("/chronicles") for c in server.calls)

        # 3. record_experience with owner_message=None and active owner_mem NEVER pollutes Zone 1!
        exp_res = await hub.record_experience(
            "minecraft",
            "旧路径MC体验不应污染TG/QQ编年史",
            visibility="owner_private",
            event_type="mc_recap",
            dedupe_key="legacy-mc-1",
            chronicle_topic="MC游玩:旧路径",
            owner_message=None,
        )
        assert exp_res.owner_memory_id == "om_2"
        assert exp_res.chronicle_written is False
        assert not any(c["path"].endswith("/chronicles") for c in server.calls)
    finally:
        await hub.close()
        await mc.close()


def test_dedupe_and_prune_helpers_directly() -> None:
    entries = [
        {
            "source": "owner_memory",
            "title": "灯塔",
            "excerpt": "BOISER要我修灯塔",
            "lineage_id": "lin_1",
        },
        {
            "source": "self",
            "title": "MC灯塔",
            "excerpt": "今天修好了灯塔顶部",
            "lineage_id": "lin_1",
        },
        {"source": "self", "title": "钻石", "excerpt": "在矿洞挖到第一颗钻石！"},
        {"source": "owner_memory", "title": "钻石重复", "excerpt": "在矿洞挖到第一颗钻石"},
    ]
    deduped = _dedupe_recall_entries(entries, max_items=6)
    assert len(deduped) == 2
    assert "BOISER要我修灯塔" in deduped[0]["excerpt"]
    assert "今天修好了灯塔顶部" in deduped[0]["excerpt"]

    dual = {
        "speaker_profile": {},
        "chronicle_recall": ["在矿洞挖到第一颗钻石", "完全无关的群聊回忆"],
    }
    pruned = _prune_duplicate_dual_chronicles(dual, deduped)
    assert pruned["chronicle_recall"] == ["完全无关的群聊回忆"]
