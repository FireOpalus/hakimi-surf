"""Regression tests for P1 #1 (PatrolDiary Self leak) & P2 #3 (standalone OwnerMemory recall)."""

from __future__ import annotations

import json
import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr

from hakimi.bot_server import assemble_chat_input
from hakimi.config import Settings
from hakimi.memory_client import MemoryServiceClient
from hakimi.memory_hub import MemoryHub
from hakimi.models import Message
from hakimi.owner_memory import OwnerMemoryStore
from hakimi.roaming_logger import PatrolDiary
from hakimi.service import Service
from hakimi.session_manager import SessionManager
from tests.fakes import FakeBili, FakeGateway, FakeSender
from tests.test_admin import TOKEN as ADMIN_TOKEN

TZ = ZoneInfo("Asia/Shanghai")
OWNER_TOK = "tok_rev_owner_secret_1111111111"
SELF_TOK = "tok_rev_self_secret_2222222222"
SESSION_TOK = "tok_rev_session_secret_3333333333"
WORLD_TOK = "tok_rev_world_secret_4444444444"


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).replace(tzinfo=TZ).timestamp()


def _extract_readonly_owner_bg(rendered: str) -> dict[str, Any]:
    match = re.search(
        r"<readonly_owner_background>(.*?)</readonly_owner_background>",
        rendered,
        flags=re.DOTALL,
    )
    assert match is not None, "missing <readonly_owner_background> block"
    return json.loads(match.group(1))


class _ZoneSSelfMockServer:
    """In-memory mock reproducing real hakimi-memory self_personal cross-domain visibility.

    Matches real hakimi-memory behavior: when ``include_all_domains=False``, rows with
    ``visibility_tier == 'self_personal'`` are returned across ALL domains, whereas
    ``self_social`` rows are domain-scoped.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.self_facts: list[dict[str, Any]] = []
        self.session_context_facts: list[dict[str, Any]] = []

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
        self.calls.append({"method": req.method, "path": path, "zone": zone, "body": body})
        if zone is None:
            return httpx.Response(401, json={"error": {"code": "invalid_token"}})

        if path == "/v1/self/experiences":
            assert isinstance(body, dict)
            fact_id = f"sf_{len(self.self_facts) + 1}"
            row = {
                "id": fact_id,
                "source": body.get("source", ""),
                "topic": body.get("topic", ""),
                "text": body.get("text", ""),
                "category": body.get("category", "experience"),
                "visibility_tier": body.get("visibility_tier", "self_personal"),
                "domain_scope": body.get("domain_scope", ""),
                "lineage_id": body.get("lineage_id") or f"lin_{len(self.self_facts) + 1}",
                "score": 0.9,
            }
            self.self_facts.append(row)
            return httpx.Response(
                200,
                json={
                    "event_id": f"se_{len(self.self_facts)}",
                    "fact_id": fact_id,
                    "lineage_id": row["lineage_id"],
                    "effective_tier": row["visibility_tier"],
                    "domain_scope": row["domain_scope"],
                    "public_projected": False,
                },
            )

        if path == "/v1/self/recall":
            assert isinstance(body, dict)
            caller_domain = str(body.get("caller_domain") or "")
            include_all = bool(body.get("include_all_domains", False))
            items: list[dict[str, Any]] = []
            for row in self.self_facts:
                if (
                    include_all
                    or row["visibility_tier"] == "self_personal"
                    or row["domain_scope"] == caller_domain
                ):
                    items.append(dict(row))
            return httpx.Response(200, json={"items": items[: int(body.get("limit") or 4)]})

        if path == "/v1/session-context":
            return httpx.Response(
                200,
                json={
                    "notebook": "",
                    "recent": [],
                    "resonance": [],
                    "recalled_facts": list(self.session_context_facts),
                },
            )

        if path.startswith("/v1/sessions/") and path.endswith("/prefetch"):
            return httpx.Response(200, json={"enabled": True, "chronicle_recall": []})

        return httpx.Response(404, json={"error": {"code": "not_found"}})


class _FixedSummaryGateway(FakeGateway):
    def __init__(self, text: str) -> None:
        super().__init__()
        self._summary_text = text

    async def generate(self, payload: Any, subject: Any, **kwargs: Any) -> str:
        await super().generate(payload, subject, **kwargs)
        return self._summary_text


@pytest.mark.asyncio
async def test_mixed_roaming_diary_never_writes_self_or_leaks_to_mc_recall(
    settings: Settings, store: Any, message: Message
) -> None:
    """P1 #1: mixed roaming summaries (private or group chat) must NEVER enter Zone S Self."""
    server = _ZoneSSelfMockServer()
    s = settings.model_copy(
        update={
            "admin_token": SecretStr(ADMIN_TOKEN),
            "owner_qq_id": "20000",
            "onebot_owner_ids": {"20000"},
            "onebot_allowed_users": {"30000"},
            "onebot_allowed_groups": {"40000"},
            "roaming_enabled": True,
            "roaming_group_ids": {"onebot:40000"},
            "memory_service_url": "http://hakimi-memory:12150",
            "memory_owner_token": SecretStr(OWNER_TOK),
            "memory_self_token": SecretStr(SELF_TOK),
            "memory_session_token": SecretStr(SESSION_TOK),
            "memory_world_token": SecretStr(WORLD_TOK),
        }
    )
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    gw = _FixedSummaryGateway("今天和BOISER私聊讨论了核心机密计划，还在群里聊了聚会细节。")
    svc = Service(s, store, gw, FakeBili(), FakeSender(), memory_client=mc)
    diary = PatrolDiary(s, store, gateway=gw, service=svc)
    await diary.initialize()

    try:
        # Day 1: owner private chat + public patrol -> mixed, MUST NOT write Self
        day1 = _ts("2026-12-19T23:56:00")
        await diary.patrol("patrol-d1", "B站红石科普公开视频摘要", now=day1)
        await diary.group(
            "priv-d1",
            message.model_copy(update={"text": "主人私聊里的核心机密计划"}),
            now=day1,
        )
        await diary.prepare_due(now=day1, force=True)

        row_d1 = await store.one("SELECT status FROM roaming_summaries WHERE day='2026-12-19'")
        assert row_d1 is not None and row_d1["status"] == "done"
        assert (
            await store.one("SELECT 1 FROM roaming_public_summaries WHERE day='2026-12-19'") is None
        )
        assert server.self_facts == []

        # Day 2: group chat + bot_reply + public patrol (0 private_chat, like live DX4600 12-20)
        day2 = _ts("2026-12-20T23:56:00")
        group_msg = message.model_copy(
            update={"kind": "group", "conversation_id": "40000", "text": "群里聊的私下聚会细节"}
        )
        await diary.patrol("patrol-d2", "B站音乐公开视频摘要", now=day2)
        await diary.group("grp-d2", group_msg, now=day2)
        await diary.bot_reply("reply-d2", group_msg, "群聊回复内容", now=day2)
        await diary.prepare_due(now=day2, force=True)

        row_d2 = await store.one("SELECT status FROM roaming_summaries WHERE day='2026-12-20'")
        assert row_d2 is not None and row_d2["status"] == "done"
        assert (
            await store.one("SELECT 1 FROM roaming_public_summaries WHERE day='2026-12-20'") is None
        )
        assert server.self_facts == []

        # Day 3: private_chat count > 0 even when text was empty (chat_excerpts == [])
        day3 = _ts("2026-12-21T23:56:00")
        await diary.patrol("patrol-d3", "B站建筑教程公开摘要", now=day3)
        await diary.group("priv-empty-d3", message.model_copy(update={"text": "   "}), now=day3)
        await diary.prepare_due(now=day3, force=True)

        row_d3 = await store.one("SELECT status FROM roaming_summaries WHERE day='2026-12-21'")
        assert row_d3 is not None and row_d3["status"] == "done"
        assert (
            await store.one("SELECT 1 FROM roaming_public_summaries WHERE day='2026-12-21'") is None
        )
        assert server.self_facts == []

        # Minecraft autonomous recall MUST see zero patrol_diary leaks
        mc_recalled = await svc.memory_hub.recall_self_memories(
            domain_scope="minecraft:server:main",
            query="机密计划 聚会",
            limit=5,
        )
        assert mc_recalled == []

        # Day 4: pure public patrol + world_event (no chat excerpts/private_chat) -> writes Self!
        gw._summary_text = "今天巡逻了B站建筑与音乐公开内容，还记录了方块世界晴天见闻。"
        day4 = _ts("2026-12-22T23:56:00")
        await diary.patrol("patrol-d4", "B站海边灯塔公开建筑视频", now=day4)
        await diary.world_event("we-d4", "minecraft", "weather", "海边放晴了", now=day4)
        await diary.prepare_due(now=day4, force=True)

        assert (
            await store.one("SELECT 1 FROM roaming_public_summaries WHERE day='2026-12-22'")
            is not None
        )
        assert len(server.self_facts) == 1
        fact = server.self_facts[0]
        assert fact["source"] == "patrol_diary"
        assert fact["visibility_tier"] == "self_personal"
        assert fact["domain_scope"] == "patrol_diary"
        assert fact["topic"] == "漫游日记:2026-12-22"
        assert "公开内容" in fact["text"]
        assert "机密计划" not in fact["text"]
    finally:
        await svc.memory_hub.close()
        await mc.close()


@pytest.mark.asyncio
async def test_pure_public_diary_with_roaming_disabled_and_group_counts_writes_self(
    settings: Settings, store: Any, message: Message
) -> None:
    """With roaming_enabled=False, anonymous group counts have no excerpts -> public Self OK."""
    self_calls: list[dict[str, Any]] = []

    class _StubHub:
        async def record_self_experience(
            self, source: str, topic: str, text: str, **kwargs: Any
        ) -> dict[str, Any]:
            self_calls.append({"source": source, "topic": topic, "text": text, **kwargs})
            return {"event_id": "se-1", "fact_id": "sf-1"}

    s = settings.model_copy(
        update={
            "owner_qq_id": "20000",
            "onebot_owner_ids": {"20000"},
            "onebot_allowed_groups": {"40000"},
            "roaming_enabled": False,
            "roaming_group_ids": {"onebot:40000"},
        }
    )
    gw = _FixedSummaryGateway("今天巡逻了几个 B 站公开视频，群里也很热闹。")
    diary = PatrolDiary(s, store, gateway=gw, service=SimpleNamespace(memory_hub=_StubHub()))
    await diary.initialize()

    day = _ts("2026-12-23T23:56:00")
    await diary.patrol("patrol-pub", "B站公开科普摘要", now=day)
    await diary.group(
        "grp-count-only",
        message.model_copy(update={"kind": "group", "conversation_id": "40000", "text": "群聊"}),
        now=day,
    )
    await diary.prepare_due(now=day, force=True)

    assert (
        await store.one("SELECT 1 FROM roaming_public_summaries WHERE day='2026-12-23'") is not None
    )
    assert len(self_calls) == 1
    assert self_calls[0]["visibility_tier"] == "self_personal"
    assert self_calls[0]["project_to_public"] is False
    assert self_calls[0]["dedupe_key"] == "patrol-diary:2026-12-23"


@pytest.mark.asyncio
async def test_standalone_self_experience_reaches_readonly_owner_background_in_prompt(
    settings: Settings, store: Any, message: Message
) -> None:
    """P2 #3: standalone Self fallback reaches owner_recalled_memories & chat prompt."""
    now = _ts("2026-12-20T18:30:00")
    s = settings.model_copy(
        update={
            "admin_token": SecretStr(ADMIN_TOKEN),
            "owner_qq_id": "20000",
            "onebot_owner_ids": {"20000"},
            "onebot_allowed_users": {"30000"},
            "onebot_allowed_groups": {"40000"},
            "memory_service_url": "",
            "memory_owner_token": SecretStr(""),
            "memory_self_token": SecretStr(""),
            "memory_session_token": SecretStr(""),
            "memory_world_token": SecretStr(""),
        }
    )
    sessions = SessionManager(s, store)
    owner_mem = OwnerMemoryStore(s, store.vault, clock=lambda: now)
    await owner_mem.initialize()
    fake_svc = SimpleNamespace(
        s=s,
        store=store,
        sessions=sessions,
        owner_memory=owner_mem,
        cloud_memory=None,
        identity=None,
        notebook=None,
        public_memory=None,
        event_ledger=None,
        memory_client=None,
        secrets=[],
    )
    hub = MemoryHub(s, fake_svc, owner_memory=owner_mem, clock=lambda: now)

    owner_dm = message.model_copy(
        update={"user_id": "20000", "kind": "private", "conversation_id": "20000"}
    )
    group_msg = message.model_copy(
        update={"user_id": "30000", "kind": "group", "conversation_id": "40000"}
    )
    friend_msg = message.model_copy(
        update={"user_id": "30000", "kind": "private", "conversation_id": "30000"}
    )

    try:
        # 1. Standalone record_self_experience writes into local OwnerMemoryStore, NOT Zone 1.
        res = await hub.record_self_experience(
            source="minecraft",
            topic="MC游玩:海边灯塔",
            text="在主服海边用石英和海晶灯搭起了一座发光灯塔",
            domain_scope="minecraft:server:main",
            dedupe_key="mc-lighthouse-standalone",
            now=now,
        )
        assert res["recorded"] is True
        assert res["owner_memory_id"] is not None
        assert not sessions.path(owner_dm).exists()

        # 2. recall_context(mode="chat", recall=True) surfaces it under owner_recalled_memories
        #    AND preserves owner_memories for backward compatibility.
        chat_ctx = await hub.recall_context(
            owner_dm,
            "主服海边灯塔建得怎么样了",
            mode="chat",
            recall=True,
            now=now + 60,
        )
        assert chat_ctx.get("owner_memories")
        recalled = chat_ctx.get("owner_recalled_memories")
        assert isinstance(recalled, list) and len(recalled) == 1
        entry = recalled[0]
        assert entry["source"] == "minecraft"
        assert entry["date"] == "2026-12-20"
        assert entry["title"] == "MC游玩:海边灯塔"
        assert "发光灯塔" in entry["excerpt"]

        # 3. Feed into bot_server.assemble_chat_input -> reaches <readonly_owner_background>!
        prompt = assemble_chat_input(
            {"current_message": "主服海边灯塔建得怎么样了", **chat_ctx},
            owner_dm,
            s,
            recall=True,
        )
        bg = _extract_readonly_owner_bg(prompt)
        assert "owner_recalled_memories" in bg
        assert any("发光灯塔" in item["excerpt"] for item in bg["owner_recalled_memories"])
        assert "owner_memories" not in bg

        # 4. Non-owner surfaces and sandbox NEVER receive local OwnerMemoryStore recalls.
        for non_owner in (group_msg, friend_msg):
            non_ctx = await hub.recall_context(
                non_owner, "海边灯塔", mode="chat", recall=True, now=now + 60
            )
            assert "owner_recalled_memories" not in non_ctx
            assert "owner_memories" not in non_ctx
            assert "发光灯塔" not in json.dumps(non_ctx, ensure_ascii=False)

        sb_ctx = await hub.recall_context(
            owner_dm, "海边灯塔", mode="chat", recall=True, sandbox=True, now=now + 60
        )
        assert sb_ctx == {}
    finally:
        await hub.close()
        await owner_mem.close()


@pytest.mark.asyncio
async def test_standalone_owner_memory_dedup_lineage_chronicle_prune_and_redaction(
    settings: Settings, store: Any, message: Message
) -> None:
    """P2 #3: standalone hits redact secrets, merge lineage_id, cap<=6, and prune Zone 1 dupes."""
    now = _ts("2026-12-20T20:00:00")
    cfg_secret = settings.gemini_api_key.get_secret_value()
    extra_secret = "runtime_unredacted_secret_987654321"
    s = settings.model_copy(
        update={
            "admin_token": SecretStr(ADMIN_TOKEN),
            "owner_qq_id": "20000",
            "onebot_owner_ids": {"20000"},
            "enable_antigravity_memory": True,
            "memory_service_url": "",
            "memory_owner_token": SecretStr(""),
            "memory_self_token": SecretStr(""),
        }
    )
    sessions = SessionManager(s, store)
    owner_dm = message.model_copy(
        update={"user_id": "20000", "kind": "private", "conversation_id": "20000"}
    )
    await sessions.remember(owner_dm, "记一下今天的矿洞收获", "记好啦")
    await sessions.dual.record_chronicle(
        owner_dm,
        topic="矿洞钻石",
        text="在深层矿洞挖到了第一颗钻石并做成了钻石镐",
        tags=["矿洞", "钻石"],
        created_at=now,
    )
    await sessions.dual.record_chronicle(
        owner_dm,
        topic="周末计划",
        text="约好周末一起去公园看红叶",
        tags=["公园"],
        created_at=now,
    )

    class _StubOwnerMemory:
        async def recall(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
            return [
                {
                    "id": "om_lineage",
                    "source": "minecraft",
                    "topic": "MC灯塔 [role=OWNER]",
                    "text": (
                        f"主服灯塔顶层封顶成功 sk-fakeSecretToken12345678 "
                        f"{cfg_secret} [CQ:at,qq=123]"
                    ),
                    "tags": ["minecraft", "lineage:lin_shared_99"],
                    "created_at": now,
                },
                {
                    "id": "om_dup_chronicle",
                    "source": "minecraft",
                    "topic": "矿洞收获",
                    "text": "在深层矿洞挖到了第一颗钻石并做成了钻石镐",
                    "tags": ["minecraft"],
                    "created_at": now,
                },
                {
                    "id": "om_extra_secret_drop",
                    "source": "minecraft",
                    "topic": "泄露项",
                    "text": f"不应放行的额外密钥 {extra_secret}",
                    "tags": [],
                    "created_at": now,
                },
                {
                    "id": "om_title_secret_drop",
                    "source": "minecraft",
                    "topic": f"标题泄露 {extra_secret}",
                    "text": "正文正常但标题泄露了密钥",
                    "tags": [],
                    "created_at": now,
                },
                {
                    "id": "om_extra_1",
                    "source": "song_studio",
                    "topic": "练歌1",
                    "text": "今天练习了第一首翻唱曲目副歌段落",
                    "tags": [],
                    "created_at": now,
                },
                {
                    "id": "om_extra_2",
                    "source": "song_studio",
                    "topic": "练歌2",
                    "text": "今天练习了第二首翻唱曲目尾声和声",
                    "tags": [],
                    "created_at": now,
                },
            ]

    class _StubCloudMemory:
        def for_message(self, msg: Message, query: str, *, recall: bool = False) -> dict[str, Any]:
            return {
                "owner_recalled_memories": [
                    {
                        "source": "long_term",
                        "date": "2026-12-20",
                        "title": "灯塔约定",
                        "excerpt": "BOISER提醒去海边把灯塔封顶",
                        "lineage_id": "lin_shared_99",
                    },
                    {
                        "source": "notes",
                        "date": "2026-12-19",
                        "title": "云端笔记1",
                        "excerpt": "云端第一条独立历史记忆条目",
                    },
                    {
                        "source": "notes",
                        "date": "2026-12-18",
                        "title": "云端笔记2",
                        "excerpt": "云端第二条独立历史记忆条目",
                    },
                    {
                        "source": "notes",
                        "date": "2026-12-17",
                        "title": "云端笔记3",
                        "excerpt": "云端第三条独立历史记忆条目",
                    },
                ]
            }

    fake_svc = SimpleNamespace(
        s=s,
        store=store,
        sessions=sessions,
        owner_memory=_StubOwnerMemory(),
        cloud_memory=_StubCloudMemory(),
        identity=None,
        notebook=None,
        public_memory=None,
        event_ledger=None,
        memory_client=None,
        secrets=[extra_secret],
    )
    hub = MemoryHub(s, fake_svc, owner_memory=fake_svc.owner_memory, clock=lambda: now)

    try:
        ctx = await hub.recall_context(owner_dm, "矿洞 钻石 灯塔 公园", mode="chat", recall=True)
        recalled = ctx["owner_recalled_memories"]
        assert len(recalled) <= 6

        # Shared lineage_id merged into a single entry combining cloud + local OwnerMemoryStore
        shared = [item for item in recalled if item.get("lineage_id") == "lin_shared_99"]
        assert len(shared) == 1
        assert "BOISER提醒去海边把灯塔封顶" in shared[0]["excerpt"]
        assert "主服灯塔顶层封顶成功" in shared[0]["excerpt"]

        # Secret redaction & neutralization & runtime-secret drop enforced
        serialized = json.dumps(recalled, ensure_ascii=False)
        for forbidden in (
            cfg_secret,
            extra_secret,
            "sk-fakeSecretToken12345678",
            "[role=",
            "[CQ:",
            "正文正常但标题泄露了密钥",
        ):
            assert forbidden not in serialized
        assert "[凭证已隐去]" in serialized
        assert "［CQ:" in serialized

        # Duplicate Zone 1 chronicle_recall entry pruned AFTER merging local om_hits
        chronicles = ctx["dual_memory_data"]["chronicle_recall"]
        assert not any("第一颗钻石" in item for item in chronicles)
        assert any("公园看红叶" in item for item in chronicles)

        # Prompt rendering carries deduplicated owner_recalled_memories cleanly
        prompt = assemble_chat_input(
            {"current_message": "矿洞 钻石 灯塔", **ctx},
            owner_dm,
            s,
            recall=True,
        )
        bg = _extract_readonly_owner_bg(prompt)
        assert len(bg["owner_recalled_memories"]) == len(recalled)
        assert extra_secret not in prompt
        assert cfg_secret not in prompt
    finally:
        await hub.close()


@pytest.mark.asyncio
async def test_unified_owner_mode_unaffected_no_local_owner_memories_key(
    settings: Settings, store: Any, message: Message
) -> None:
    """Confirm unified_owner=True mode skips local OwnerMemoryStore recall as before."""
    server = _ZoneSSelfMockServer()
    server.session_context_facts = [
        {
            "id": "z2_1",
            "source": "owner_memory",
            "date": "2026-12-20",
            "topic": "远端记忆",
            "text": "远端统一记忆服务返回的条目",
        }
    ]
    s = settings.model_copy(
        update={
            "admin_token": SecretStr(ADMIN_TOKEN),
            "owner_qq_id": "20000",
            "onebot_owner_ids": {"20000"},
            "memory_service_url": "http://hakimi-memory:12150",
            "memory_owner_token": SecretStr(OWNER_TOK),
            "memory_self_token": SecretStr(SELF_TOK),
            "memory_session_token": SecretStr(SESSION_TOK),
            "memory_world_token": SecretStr(WORLD_TOK),
        }
    )
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender(), memory_client=mc)
    hub = MemoryHub(s, svc, memory_client=mc)
    owner_dm = message.model_copy(
        update={"user_id": "20000", "kind": "private", "conversation_id": "20000"}
    )
    try:
        ctx = await hub.recall_context(owner_dm, "远端", mode="chat", recall=True)
        assert "owner_memories" not in ctx
        assert len(ctx["owner_recalled_memories"]) == 1
        assert ctx["owner_recalled_memories"][0]["title"] == "远端记忆"
    finally:
        await hub.close()
        await mc.close()
