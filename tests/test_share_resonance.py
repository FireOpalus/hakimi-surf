"""Tests for Pillar C: ShareResonanceEngine, decoupled quotas, untainted channel & engagement."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from hakimi.life_engine import GROUP_SCRUBBED_INTENT_NOTE, LifeEngine, LifeEngineConfig
from hakimi.models import Message
from hakimi.modules.actions import ActionCall, NoArgs
from hakimi.modules.base import sanitize_sensor_text
from hakimi.owner_memory import OwnerMemoryStore
from hakimi.service import Service
from hakimi.share_resonance import ResonanceConfig, ShareResonanceEngine, _seal_context
from hakimi.social_speak import speak_proactive
from hakimi.world_experience import MAX_ENGAGEMENT_SOCIAL_RECOVERY, SOCIAL_LOW
from tests.fakes import FakeBili, FakeGateway, FakeSender

ZONE = ZoneInfo("Asia/Shanghai")


def _ts(hour: int, minute: int = 0, day: int = 20) -> float:
    return datetime(2026, 11, day, hour, minute, tzinfo=ZONE).timestamp()


def _make_settings(settings: Any, *, groups: set[str] | None = None) -> Any:
    allowed = groups if groups is not None else {"40000", "50000"}
    return settings.model_copy(
        update={
            "onebot_enabled": True,
            "onebot_mode": "http",
            "onebot_api_url": "http://127.0.0.1:3000",
            "onebot_self_id": "10000",
            "owner_qq_id": "20000",
            "onebot_allowed_groups": allowed,
            "qq_enabled": False,
            "proactive_dm_enabled": True,
            "quiet_hours": "23:30-08:30",
            "gemini_api_key": SecretStr("AIzaFakeSecretKeyForRedactionTest99999"),
            "group_policies": {f"onebot:{gid}": "at_only" for gid in allowed},
        }
    )


async def _make_service(
    settings: Any,
    store: Any,
    *,
    now_ref: list[float],
    gateway: Any = None,
    groups: set[str] | None = None,
) -> tuple[Service, LifeEngine]:
    s = _make_settings(settings, groups=groups)
    gw = gateway or FakeGateway()
    sender = FakeSender()
    svc = Service(s, store, gw, FakeBili(), sender)
    svc.world_state.clock = lambda: now_ref[0]
    svc.proactive.clock = lambda: now_ref[0]
    await svc.world_state.initialize()
    await svc.proactive.initialize()
    qq_mod = svc.modules.get("qq_social")
    if qq_mod is not None:
        qq_mod.connected = lambda: True
    engine = LifeEngine(svc, clock=lambda: now_ref[0])
    svc.life_engine = engine
    await engine.initialize()
    return svc, engine


def _seed_active_group(svc: Service, gid: str, now: float) -> Message:
    """Seed 2 recent distinct non-bot user messages in svc.hot so _group_activity_ok passes."""
    last_msg: Message | None = None
    for idx, uid in enumerate(("30001", "30002")):
        msg = Message(
            platform="onebot",
            bot_id="10000",
            event_id=f"hot:{gid}:{int(now)}:{idx}",
            user_id=uid,
            conversation_id=gid,
            kind="group",
            text=f"群里活跃聊天消息 {idx}",
            addressed=False,
            created_at=now - 120 + idx * 60,
        )
        svc.hot.observe(msg)
        last_msg = msg
    assert last_msg is not None
    return last_msg


class _SpyEmbedder:
    def __init__(self, blob: bytes | None = b"E1\x02\x00\x00<\x00\x00") -> None:
        self.blob = blob
        self.calls: list[dict[str, Any]] = []

    async def embed_one(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_QUERY",
        budget_lane: str = "proactive",
        subject: str = "",
        purpose: str = "",
    ) -> bytes | None:
        self.calls.append(
            {
                "text": text,
                "task_type": task_type,
                "budget_lane": budget_lane,
                "subject": subject,
                "purpose": purpose,
            }
        )
        return self.blob


class _SpyOwnerMemory:
    def __init__(self, hits: list[dict[str, Any]]) -> None:
        self.hits = hits
        self.calls: list[tuple[str, bytes | None]] = []

    async def probe_resonance(
        self,
        query_text: str,
        query_vector: bytes | None = None,
        *,
        limit: int = 2,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append((query_text, query_vector))
        return list(self.hits[:limit])


class _SpyCloudMemory:
    def __init__(self, hits: list[dict[str, Any]]) -> None:
        self.hits = hits
        self.calls: list[tuple[str, bytes | None, Any]] = []

    def probe_resonance(
        self,
        query_text: str,
        query_vector: bytes | None = None,
        *,
        limit: int = 2,
        message: Any = None,
    ) -> list[dict[str, Any]]:
        self.calls.append((query_text, query_vector, message))
        return list(self.hits[:limit])


class _SpyDualMemory:
    def __init__(self, by_scope: dict[str, list[dict[str, Any]]]) -> None:
        self.by_scope = by_scope
        self.calls: list[tuple[str, str, str, bytes | None]] = []

    async def probe_resonance(
        self,
        message: Message,
        query_text: str,
        query_vector: bytes | None = None,
        *,
        limit: int = 2,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        scope_key = (
            f"owner:{message.user_id}"
            if message.kind == "private"
            else f"{message.platform}:{message.conversation_id}"
        )
        self.calls.append((message.kind, scope_key, query_text, query_vector))
        return list(self.by_scope.get(scope_key, [])[:limit])


class _CapturingSpeakGateway(FakeGateway):
    def __init__(self, reply_text: str = "刚刷到这个超有意思！") -> None:
        super().__init__()
        self.reply_text = reply_text
        self.plan_json: str | None = None

    async def generate(self, payload, subject, **kwargs):
        self.calls.append(("generate", payload, kwargs))
        if kwargs.get("life_plan") and self.plan_json is not None:
            return self.plan_json
        return self.reply_text


async def test_directed_results_skip_resonance_before_probing(settings, store):
    now = [_ts(15)]
    svc, _ = await _make_service(settings, store, now_ref=now)
    embedder = _SpyEmbedder()
    svc.share_resonance = ShareResonanceEngine(svc, embedder=embedder, clock=lambda: now[0])
    try:
        for source in ("hands", "sample"):
            await svc.world_state.publish_event(
                source,
                "hands_task_completed" if source == "hands" else "completed",
                {"title": "仅原群接收", "reply_scope": "onebot:50000"},
                importance="high",
                now=now[0],
            )
        await asyncio.gather(*list(svc.background_tasks))
        assert not embedder.calls
        # Ordinary high-priority discoveries must still reach the same subscriber.
        await svc.world_state.publish_event(
            "sample", "discovery", {"title": "公开见闻"}, importance="high", now=now[0]
        )
        await asyncio.gather(*list(svc.background_tasks))
        assert len(embedder.calls) == 1 and "公开见闻" in embedder.calls[0]["text"]
    finally:
        await svc.stop()


@pytest.mark.parametrize("queued", [True, False])
async def test_legacy_direct_result_cannot_reach_another_chat(settings, store, monkeypatch, queued):
    now = [_ts(15)]
    gw = _CapturingSpeakGateway()
    svc, engine = await _make_service(settings, store, now_ref=now, gateway=gw, groups={"40000"})
    scope = "onebot:40000"
    memories = _SpyDualMemory(
        {scope: [{"id": "m1", "source": "chronicle", "text": "红石电梯", "score": 0.95}]}
    )
    resonance = ShareResonanceEngine(svc, dual_memory=memories, clock=lambda: now[0])
    svc.share_resonance = resonance
    try:
        if queued:
            _seed_active_group(svc, "40000", now[0])
        # The previous host materialized a group share from a private Hands result.
        # Its sealed snapshot carries the source and type but no reply_scope.
        with monkeypatch.context() as previous:
            previous.setattr(svc.world_state, "public_event_filter", None)
            hits = await resonance.on_public_experience(
                source="hands",
                event_type="hands_task_completed",
                title="红石电梯私人报价",
                summary="定向结果",
                source_event_id="old-hands-result",
                novelty=0.9,
                now=now[0],
            )
        assert len(hits) == 1 and hits[0]["enqueued"] is queued
        assert not await resonance.pending_for_context(scope, now=now[0])
        if queued:
            tick = await engine.tick_gatekeeper_once(now=now[0] + 2)
            assert tick["outcomes"] == {"gated_skip": 1}
            ticket = await store.one(
                "SELECT result_reason FROM scheduled_intents WHERE id=?", (hits[0]["intent_id"],)
            )
            assert ticket["result_reason"] == "resonance_share_unavailable"
        else:
            _seed_active_group(svc, "40000", now[0])
            assert not await resonance.pop_due_shares(scope, now=now[0] + 2)
            row = await store.one(
                "SELECT status FROM pending_shares WHERE id=?", (hits[0]["share_id"],)
            )
            assert row["status"] == "dismissed"
        assert not any(call[0] == "generate" for call in gw.calls)
    finally:
        await svc.stop()


# ---------------------------------------------------------------------------
# 1. Strict One-Way Privacy Isolation + Vault Encryption + Scope Binding
# ---------------------------------------------------------------------------


async def test_one_way_privacy_isolation_and_vault_sealing(settings, store):
    now = [_ts(15, 0)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000", "50000"})

    owner_secret_mem = "BOISER私密计划：下周去冰岛看极光并准备求婚戒指"
    group_a_mem = "群A上周大家一起讨论空洞骑士丝之歌Boss打法"
    group_b_mem = "群B独家秘密：周末组织线下桌游聚会"

    embedder = _SpyEmbedder()
    owner_mem = _SpyOwnerMemory(
        [
            {
                "id": "om-1",
                "source": "owner_chat",
                "topic": "丝之歌和冰岛行程",
                "text": owner_secret_mem,
                "score": 0.85,
                "entities": ["丝之歌", "冰岛"],
            }
        ]
    )
    cloud_mem = _SpyCloudMemory(
        [
            {
                "id": "cl-1",
                "source": "cloud:notes",
                "topic": "Owner桌面笔记",
                "text": "Owner云端私密备忘：丝之歌攻略心得",
                "score": 0.80,
                "entities": ["丝之歌"],
            }
        ]
    )
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "ga-1",
                    "source": "chronicle",
                    "topic": "丝之歌讨论",
                    "text": group_a_mem,
                    "score": 0.82,
                    "entities": ["丝之歌"],
                }
            ],
            "onebot:50000": [
                {
                    "id": "gb-1",
                    "source": "chronicle",
                    "topic": "线下桌游",
                    "text": group_b_mem,
                    "score": 0.88,
                    "entities": ["桌游"],
                }
            ],
        }
    )

    resonance = ShareResonanceEngine(
        svc,
        embedder=embedder,
        owner_memory=owner_mem,
        dual_memory=dual_mem,
        owner_cloud_memory=cloud_mem,
        clock=lambda: now[0],
        # Allow 3 total targets (Owner + 2 groups) here to verify strict 3-way isolation
        # on the same experience; Top-1 Winner-Takes-All default is verified in dedicated tests.
        config=ResonanceConfig(max_targets_per_topic=3, max_group_targets_per_topic=2),
    )
    await resonance.initialize()

    # Include an API key secret in the experience to verify redaction before embedding/storage!
    raw_secret = "AIzaFakeSecretKeyForRedactionTest99999"
    results = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="空洞骑士丝之歌最新实机演示",
        summary=f"刚刷到丝之歌新预告片，附带误入秘钥 {raw_secret}",
        ref="BV1SILKSONG01",
        novelty=0.6,
        now=now[0],
    )

    # Embedder called ONCE with sanitized query text (secret scrubbed)
    assert len(embedder.calls) == 1
    assert raw_secret not in embedder.calls[0]["text"]
    assert embedder.calls[0]["task_type"] == "RETRIEVAL_QUERY"
    assert embedder.calls[0]["budget_lane"] == "proactive"
    assert embedder.calls[0]["purpose"] == "share_resonance"

    # Owner memory & cloud memory probed ONLY ONCE (exclusively for Owner target, NEVER for groups)
    assert len(owner_mem.calls) == 1
    assert len(cloud_mem.calls) == 1
    assert cloud_mem.calls[0][2].kind == "private"

    by_scope = {r["target_scope"]: r for r in results}
    assert {"owner:20000", "onebot:40000", "onebot:50000"} == set(by_scope)

    # Verify strict one-way isolation in sealed payloads & context retrieval
    owner_share = await resonance.load_share_for_scope(
        by_scope["owner:20000"]["share_id"], "owner:20000"
    )
    group_a_share = await resonance.load_share_for_scope(
        by_scope["onebot:40000"]["share_id"], "onebot:40000"
    )
    group_b_share = await resonance.load_share_for_scope(
        by_scope["onebot:50000"]["share_id"], "onebot:50000"
    )

    assert owner_share is not None and owner_share["is_owner"] is True
    assert group_a_share is not None and group_a_share["is_owner"] is False
    assert group_b_share is not None and group_b_share["is_owner"] is False

    # Group A sees ONLY Group A memory (never Owner, Cloud, or Group B memory)
    ga_serialized = json.dumps(group_a_share, ensure_ascii=False)
    assert group_a_mem in ga_serialized
    assert owner_secret_mem not in ga_serialized
    assert "冰岛" not in ga_serialized
    assert "Owner云端私密备忘" not in ga_serialized
    assert group_b_mem not in ga_serialized
    assert raw_secret not in ga_serialized

    # Group B sees ONLY Group B memory
    gb_serialized = json.dumps(group_b_share, ensure_ascii=False)
    assert "周末组织线下桌游聚会" in gb_serialized
    assert owner_secret_mem not in gb_serialized
    assert group_a_mem not in gb_serialized

    # Cross-scope load_share_for_scope MUST reject strictly BEFORE unsealing
    assert (
        await resonance.load_share_for_scope(by_scope["owner:20000"]["share_id"], "onebot:40000")
        is None
    )
    assert (
        await resonance.load_share_for_scope(by_scope["onebot:50000"]["share_id"], "onebot:40000")
        is None
    )
    assert (
        await resonance.load_share_for_scope(by_scope["onebot:40000"]["share_id"], "owner:20000")
        is None
    )

    # Vault sealing at rest: raw SQLite payload_blob must not contain plaintext memories or text
    rows = await store.all("SELECT id, target_scope, payload_blob FROM pending_shares")
    assert len(rows) == 3
    for row in rows:
        blob = bytes(row["payload_blob"])
        assert "丝之歌".encode() not in blob
        assert "冰岛".encode() not in blob
        assert "桌游".encode() not in blob
        assert raw_secret.encode() not in blob

    # pending_for_context strictly scoped
    ctx_a = await resonance.pending_for_context("onebot:40000", now=now[0])
    assert len(ctx_a) == 1
    assert "冰岛" not in json.dumps(ctx_a, ensure_ascii=False)
    assert group_b_mem not in json.dumps(ctx_a, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 2. Untainted Public Resonance Channel vs Planner Taint Wall Preservation
# ---------------------------------------------------------------------------


async def test_untainted_group_resonance_channel_vs_planner_taint_wall(settings, store):
    now = [_ts(15, 0)]
    gw = _CapturingSpeakGateway()
    svc, engine = await _make_service(settings, store, now_ref=now, gateway=gw, groups={"40000"})

    # Seed Owner memory & private ledger event so Planner run is tainted by Owner memory!
    owner_msg = Message(
        platform="onebot",
        bot_id="10000",
        event_id="owner-priv-1",
        user_id="20000",
        conversation_id="20000",
        kind="private",
        text="秘密约定明天两点打BOSS",
        addressed=True,
        created_at=now[0] - 120,
    )
    await svc.sessions.remember(owner_msg, "秘密约定明天两点打BOSS", "好嘟BOISER，我记住啦")
    await svc.event_ledger.post(
        "owner_chat",
        "commitment",
        "明天下午两点私密约好和BOISER去打隐藏BOSS",
        visibility="owner_private",
        now=now[0] - 60,
    )
    await svc.proactive.on_connection(True)

    gw.plan_json = json.dumps(
        {
            "current_module": "idle",
            "focus_level": "LOW",
            "mood": "calm",
            "mood_longnick": "",
            "rest_minutes": 0,
            "intents": [
                {
                    "action_name": "social.speak",
                    "arguments_json": "{}",
                    "target_scope": "onebot:40000",
                    "delay_minutes": 20,
                    "ttl_minutes": 60,
                    "intent_note": "刚才和BOISER私聊约了打隐藏BOSS，去群里聊聊",
                    "allow_desktop_care": False,
                },
                {
                    "action_name": "social.speak",
                    "arguments_json": "{}",
                    "target_scope": "owner",
                    "delay_minutes": 25,
                    "ttl_minutes": 60,
                    "intent_note": "提醒BOISER别忘了隐藏BOSS约定",
                    "allow_desktop_care": False,
                },
            ],
            "agenda_changes": [],
            "ledger_posts": [],
            "ledger_consumes": [],
        },
        ensure_ascii=False,
    )

    plan_res = await engine.trigger_plan_once(now=now[0])
    assert plan_res["intents_enqueued"] == 2

    # Planner group ticket MUST still be scrubbed to GROUP_SCRUBBED_INTENT_NOTE!
    planner_group = await store.one(
        "SELECT origin, intent_note_json FROM scheduled_intents "
        "WHERE origin='planner' AND target_scope='onebot:40000'"
    )
    assert planner_group is not None
    assert json.loads(planner_group["intent_note_json"])["note"] == sanitize_sensor_text(
        GROUP_SCRUBBED_INTENT_NOTE, svc.s
    )

    # Forged resonance group ticket WITHOUT untainted_public_share=True MUST be rejected!
    with pytest.raises(ValueError, match="action_origin_forbidden"):
        await engine.enqueue_resonance_intent(
            action_name="social.speak",
            target_module="social_presence",
            target_scope="onebot:40000",
            action_type="group_share",
            execute_after=now[0],
            expire_at=now[0] + 1800,
            intent_note="未标记纯净来源的群分享",
            gate_condition={"resonance_share_id": "forged"},
            dedupe_key="resonance:forged",
            now=now[0],
        )

    # Pure public resonance ticket WITH untainted_public_share=True keeps its public intent_note
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "g40-1",
                    "source": "chronicle",
                    "topic": "红石电梯",
                    "text": "群里前几天讨论过怎么做无声红石电梯",
                    "score": 0.85,
                    "entities": ["红石电梯"],
                }
            ]
        }
    )
    _seed_active_group(svc, "40000", now[0])
    resonance = ShareResonanceEngine(svc, dual_memory=dual_mem, clock=lambda: now[0])
    await resonance.initialize()
    res = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="超小型红石电梯教学",
        summary="一个三格宽的静音红石电梯设计",
        ref="BV1REDSTONE9",
        novelty=0.7,
        now=now[0],
    )
    group_hit = next(item for item in res if item["target_scope"] == "onebot:40000")
    assert group_hit["enqueued"] is True
    assert group_hit["intent_id"]

    res_ticket = await store.one(
        "SELECT origin, gate_condition_json, intent_note_json FROM scheduled_intents WHERE id=?",
        (group_hit["intent_id"],),
    )
    assert res_ticket["origin"] == "resonance"
    gate = json.loads(res_ticket["gate_condition_json"])
    assert gate["untainted_public_share"] is True
    assert gate["resonance_share_id"] == group_hit["share_id"]
    note = json.loads(res_ticket["intent_note_json"])["note"]
    assert note != GROUP_SCRUBBED_INTENT_NOTE
    assert "红石电梯" in note


# ---------------------------------------------------------------------------
# 3. Immediate Impulse vs Quiet-Hours Warm Pending Pool ("念念不忘")
# ---------------------------------------------------------------------------


async def test_immediate_impulse_vs_quiet_hours_pending_pool(settings, store):
    # Quiet hours: 23:30-08:30 -> test at 05:00 (quiet) then 10:00 (awake, within 6h routine TTL)
    now = [_ts(5, 0)]
    svc, engine = await _make_service(settings, store, now_ref=now, groups={"40000"})

    owner_mem = _SpyOwnerMemory(
        [
            {
                "id": "om-cat",
                "source": "owner_chat",
                "topic": "机械键盘轴体",
                "text": "BOISER前阵子在挑静音红轴机械键盘",
                "score": 0.62,
                "entities": ["机械键盘"],
            }
        ]
    )
    # Same 0.50 score + 0.50 novelty => impulse = 0.72*0.50 + 0.28*0.50 = 0.50:
    # exceeds Owner threshold (0.42) but stays below Group threshold (0.54)!
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "g-low",
                    "source": "chronicle",
                    "topic": "外设",
                    "text": "群里顺嘴提过一次键盘",
                    "score": 0.48,
                    "entities": ["键盘"],
                }
            ]
        }
    )

    resonance = ShareResonanceEngine(
        svc,
        embedder=None,  # lexical / fallback path with embedder=None!
        owner_memory=owner_mem,
        dual_memory=dual_mem,
        clock=lambda: now[0],
    )
    await resonance.initialize()

    quiet_res = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="超静音矮轴键盘拆解测评",
        summary="实测声音比普通静音红轴还小一半",
        ref="BV1KEYB00001",
        novelty=0.5,
        now=now[0],
    )
    # Owner triggered, group did not (Owner threshold < Group threshold)
    assert len(quiet_res) == 1
    assert quiet_res[0]["target_scope"] == "owner:20000"
    assert quiet_res[0]["enqueued"] is False
    assert quiet_res[0]["queued_reason"] in {"quiet_hours", "sleeping"}

    # Zero immediate tickets enqueued during quiet hours
    assert (await store.one("SELECT COUNT(*) FROM scheduled_intents"))[0] == 0

    # Kept warm in pending_shares ("念念不忘") for context recall!
    warm = await resonance.pending_for_context("owner:20000", now=now[0] + 60)
    assert len(warm) == 1
    assert warm[0]["experience"]["ref"] == "BV1KEYB00001"

    # Next morning at 10:00 (active window): pop_due_shares promotes it immediately!
    now[0] = _ts(10, 0)
    promoted = await resonance.pop_due_shares("owner:20000", now=now[0])
    assert len(promoted) == 1
    assert promoted[0]["enqueued"] is True
    assert promoted[0]["id"] == quiet_res[0]["share_id"]

    row = await store.one(
        "SELECT origin, target_scope, status FROM scheduled_intents WHERE id=?",
        (promoted[0]["intent_id"],),
    )
    assert row["origin"] == "resonance"
    assert row["target_scope"] == "owner:20000"
    assert row["status"] == "pending"

    # Second pop_due_shares does NOT duplicate while ticket is already pending
    assert await resonance.pop_due_shares("owner:20000", now=now[0] + 10) == []


# ---------------------------------------------------------------------------
# 4. Decoupled Owner / Group Proactive Quotas & Legacy Backward Compatibility
# ---------------------------------------------------------------------------


async def test_decoupled_owner_and_group_proactive_quotas(settings, store):
    now = [_ts(15, 0)]
    svc, engine = await _make_service(settings, store, now_ref=now, groups={"40000"})

    # Backward compatibility: legacy config without new keys validates cleanly
    legacy_cfg = LifeEngineConfig.model_validate({"max_proactive_per_day": 4})
    assert legacy_cfg.max_owner_proactive_per_day is None
    assert legacy_cfg.max_group_proactive_per_day is None
    assert legacy_cfg.resonance_enabled is True

    # Decoupled mode: Owner=3/day, Group=1/day, shared fallback=6/day
    await engine.set_config(
        {
            "max_proactive_per_day": 6,
            "max_owner_proactive_per_day": 3,
            "max_group_proactive_per_day": 1,
        }
    )
    cfg = engine.config
    gate = engine.gatekeeper

    # Record 1 completed group share -> Group hits limit (1/1), Owner still allowed (0/3)!
    g_id = await engine.enqueue_resonance_intent(
        action_name="social.speak",
        target_module="social_presence",
        target_scope="onebot:40000",
        action_type="group_share",
        execute_after=now[0] - 10,
        expire_at=now[0] + 600,
        intent_note="群里分享一下新发现",
        gate_condition={"untainted_public_share": True, "resonance_share_id": "s-g1"},
        dedupe_key="res:g1",
        now=now[0] - 10,
    )
    await svc.world_state.mark_intent(g_id, "done", now=now[0] - 5)

    assert await gate.daily_limit_allows("social.speak", "onebot:40000", now[0], cfg) is False
    assert await gate.daily_limit_allows("social.speak", "owner:20000", now[0], cfg) is True

    # Record 3 completed Owner DMs -> Owner hits limit (3/3), independently of Group!
    for idx in range(3):
        o_id = await engine.enqueue_resonance_intent(
            action_name="social.speak",
            target_module="social_presence",
            target_scope="owner:20000",
            action_type="social_presence_milestone_share",
            execute_after=now[0] - 10,
            expire_at=now[0] + 600,
            intent_note=f"给BOISER分享第{idx + 1}条发现",
            gate_condition={"resonance_share_id": f"s-o{idx}"},
            dedupe_key=f"res:o{idx}",
            now=now[0] - 10,
        )
        await svc.world_state.mark_intent(o_id, "done", now=now[0] - 5)

    assert await gate.daily_limit_allows("social.speak", "owner:20000", now[0], cfg) is False

    # Partial decoupling: Owner dedicated=5, Group falls back to max_proactive_per_day=2
    # Owner's 3 DMs MUST NOT starve Group's fallback budget of 2 (Group has only used 1)!
    await engine.set_config(
        {
            "max_proactive_per_day": 2,
            "max_owner_proactive_per_day": 5,
            "max_group_proactive_per_day": None,
        }
    )
    assert (
        await gate.daily_limit_allows("social.speak", "owner:20000", now[0], engine.config) is True
    )
    assert (
        await gate.daily_limit_allows("social.speak", "onebot:40000", now[0], engine.config) is True
    )

    # Legacy mode (both None): all 4 messages count together against max_proactive_per_day=4 -> full
    await engine.set_config(
        {
            "max_proactive_per_day": 4,
            "max_owner_proactive_per_day": None,
            "max_group_proactive_per_day": None,
        }
    )
    assert (
        await gate.daily_limit_allows("social.speak", "owner:20000", now[0], engine.config) is False
    )
    assert (
        await gate.daily_limit_allows("social.speak", "onebot:40000", now[0], engine.config)
        is False
    )


# ---------------------------------------------------------------------------
# 5. Engagement Positive / Negative Feedback Loop ("捧场正循环") & Battery Recovery
# ---------------------------------------------------------------------------


async def _read_engagement(resonance: ShareResonanceEngine, scope: str) -> dict:
    async with resonance.store.lock:
        return await resonance._load_engagement_tx(scope)


async def _apply_lazy_ignore(resonance: ShareResonanceEngine, scope: str, now: float) -> bool:
    async with resonance.store.transaction():
        before = await resonance._load_engagement_tx(scope)
        after = await resonance._apply_lazy_ignore_tx(scope, now)
    return after["ignore_streak"] > before["ignore_streak"]


async def test_engagement_positive_negative_feedback_loop_and_battery(settings, store):
    now = [_ts(15, 0)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000"})

    # Lower social battery to 50 so we can observe capped recovery + idempotency
    async with store.transaction():
        await store.db.execute("UPDATE world_social_battery SET charge=50.0 WHERE id=1")

    exp = svc.world_state.experience
    # Direct WorldExperience idempotent & capped helper test
    rec1 = await exp.boost_from_engagement("r1", now=now[0], amount=10.0)
    assert rec1 == pytest.approx(MAX_ENGAGEMENT_SOCIAL_RECOVERY)
    rec1_dup = await exp.boost_from_engagement("r1", now=now[0] + 1, amount=10.0)
    assert rec1_dup == 0.0
    assert await exp.battery(None, now[0]) == pytest.approx(50.0 + MAX_ENGAGEMENT_SOCIAL_RECOVERY)

    resonance = ShareResonanceEngine(svc, clock=lambda: now[0])
    await resonance.initialize()
    scope = "onebot:40000"

    base_cd = resonance.effective_cooldown_seconds(scope, is_owner=False)

    # Positive engagement loop via real record_shared + check_inbound_engagement path:
    # streak rises, boost caps at +0.15, cooldown shrinks, battery heals
    for i in range(4):
        share_ts = now[0] + i * 20
        await resonance.record_shared(scope, now=share_ts)
        assert (
            await resonance.check_inbound_engagement(
                scope, now=share_ts + 10, receipt_id=f"eng-{i}"
            )
            is True
        )
    st = await _read_engagement(resonance, scope)
    assert st["streak"] == 4
    assert st["ignore_streak"] == 0
    assert st["boost"] == pytest.approx(0.15)  # capped at +0.15
    short_cd = resonance.effective_cooldown_seconds(
        scope, is_owner=False, streak=st["streak"], ignore_streak=st["ignore_streak"]
    )
    assert short_cd < base_cd
    assert await exp.battery(None, now[0] + 80) > 56.0

    # Negative engagement (lazy ignore after 20 min without reply)
    share_t = now[0] + 200
    await resonance.record_shared(scope, now=share_t)
    # 10 minutes later: within 20-min grace window -> no ignore penalty yet
    assert await _apply_lazy_ignore(resonance, scope, share_t + 600) is False
    # 25 minutes later: lazy ignore triggers ONCE
    assert await _apply_lazy_ignore(resonance, scope, share_t + 1500) is True
    # Repeated check at 30 minutes does NOT double-penalize the same share
    assert await _apply_lazy_ignore(resonance, scope, share_t + 1800) is False

    after_ignore = await _read_engagement(resonance, scope)
    assert after_ignore["streak"] == 0
    assert after_ignore["ignore_streak"] == 1
    assert after_ignore["boost"] < 0.15

    # Repeated ignores clamp boost at -0.20 and extend cooldown
    for i in range(6):
        s_i = share_t + 2000 + i * 2000
        await resonance.record_shared(scope, now=s_i)
        assert await _apply_lazy_ignore(resonance, scope, s_i + 1500) is True
    neg = await _read_engagement(resonance, scope)
    assert neg["boost"] == pytest.approx(-0.20)
    long_cd = resonance.effective_cooldown_seconds(
        scope, is_owner=False, streak=neg["streak"], ignore_streak=neg["ignore_streak"]
    )
    assert long_cd > base_cd

    # Inbound reply within 15 min of a share auto-credits engagement via check_inbound_engagement
    share_t2 = share_t + 20000
    await resonance.record_shared(scope, now=share_t2)
    credited = await resonance.check_inbound_engagement(scope, now=share_t2 + 300)
    assert credited is True
    # Duplicate inbound reply for the same share does NOT double-credit
    assert await resonance.check_inbound_engagement(scope, now=share_t2 + 360) is False
    final_st = await _read_engagement(resonance, scope)
    assert final_st["streak"] == 1
    assert final_st["ignore_streak"] == 0


# ---------------------------------------------------------------------------
# 6. social_speak Resonance Memory Injection (220-token limit) & Delivery Marking
# ---------------------------------------------------------------------------


async def test_social_speak_resonance_injection_and_mark_delivered(settings, store):
    now = [_ts(15, 0)]
    gw = _CapturingSpeakGateway(reply_text="刚刷到超赞的红石电梯教程，想起你们前几天聊过这个！")
    svc, engine = await _make_service(
        settings, store, now_ref=now, gateway=gw, groups={"40000", "50000"}
    )

    long_summary = (
        "这是一段非常详细的公开见闻摘要，" + "包含红石电路延迟中继器与静音活塞设计细节，" * 12
    )
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "m-a1",
                    "source": "chronicle",
                    "topic": "红石电梯",
                    "text": "群友上周问过怎么把红石电梯声音压到最小",
                    "score": 0.90,
                    "entities": ["红石电梯", "静音活塞"],
                }
            ]
        }
    )
    owner_mem = _SpyOwnerMemory(
        [
            {
                "id": "m-owner",
                "source": "owner_chat",
                "topic": "私密日记",
                "text": "BOISER私密备忘绝不能进群",
                "score": 0.95,
                "entities": ["私密"],
            }
        ]
    )
    _seed_active_group(svc, "40000", now[0])
    # Allow both Owner and Group A here to test cross-scope share_id spoofing + Group delivery
    resonance = ShareResonanceEngine(
        svc,
        owner_memory=owner_mem,
        dual_memory=dual_mem,
        clock=lambda: now[0],
        config=ResonanceConfig(max_targets_per_topic=2, max_group_targets_per_topic=1),
    )
    await resonance.initialize()
    svc.share_resonance = resonance

    hits = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="红石静音电梯原理讲解",
        summary=long_summary,
        ref="BV1ELEVATOR1",
        novelty=0.6,
        now=now[0],
    )
    group_hit = next(h for h in hits if h["target_scope"] == "onebot:40000")
    assert group_hit["enqueued"] is True
    assert group_hit["intent_id"]
    owner_hit = next(h for h in hits if h["target_scope"] == "owner:20000")

    group_msg = Message(
        platform="onebot",
        bot_id="10000",
        event_id="jit:res-test",
        user_id="0",
        conversation_id="40000",
        kind="group",
        text="",
        addressed=True,
        created_at=now[0],
    )

    # Attempting to pass Owner's share_id into a Group speak call MUST be blocked!
    mismatched_ticket = {
        "id": "t-mismatch",
        "origin": "resonance",
        "target_module": "social_presence",
        "target_scope": "onebot:40000",
        "action_type": "group_share",
        "mood": "pleased",
        "gate_condition": {
            "untainted_public_share": True,
            "resonance_share_id": owner_hit["share_id"],
        },
        "intent_note": {"note": "尝试跨作用域"},
    }
    mismatch_out = await speak_proactive(
        svc, group_msg, ActionCall(mismatched_ticket, NoArgs(), now[0])
    )
    assert mismatch_out.status == "gated_skip"
    assert mismatch_out.reason == "resonance_share_unavailable"
    assert not gw.calls

    # Legitimate Group A resonance share injects local resonance_memories + 220-token material
    valid_ticket = {
        "id": group_hit["intent_id"],
        "origin": "resonance",
        "target_module": "social_presence",
        "target_scope": "onebot:40000",
        "action_type": "group_share",
        "mood": "pleased",
        "gate_condition": {
            "untainted_public_share": True,
            "resonance_share_id": group_hit["share_id"],
        },
        "intent_note": {"note": "红石静音电梯分享"},
    }
    # Mark intent executing so deliver_proactive_jit expected_bubbles update succeeds
    await svc.world_state.claim(group_hit["intent_id"], now[0])
    out = await speak_proactive(svc, group_msg, ActionCall(valid_ticket, NoArgs(), now[0]))
    assert out.status == "done"
    assert len(gw.calls) == 1

    gen_payload = gw.calls[0][1]
    jit = gen_payload["jit_proactive_intent"]
    assert "resonance_memories" in jit and len(jit["resonance_memories"]) == 1
    assert "红石电梯" in jit["resonance_memories"][0]["topic"]
    assert "BOISER私密备忘" not in json.dumps(gen_payload, ensure_ascii=False)
    # Material summary relaxed beyond 90 tokens (len > 100 chars of Chinese text!)
    assert len(jit["module_material"]) > 110
    assert jit["resonance_experience"]["ref"] == "BV1ELEVATOR1"

    # Confirmed delivery marked pending_share as 'delivered' AND recorded last_shared_at!
    assert await resonance.load_share_for_scope(group_hit["share_id"], "onebot:40000") is None
    delivered_row = await resonance.load_share_for_scope(
        group_hit["share_id"], "onebot:40000", include_delivered=True
    )
    assert delivered_row is not None and delivered_row["status"] == "delivered"
    eng = await _read_engagement(resonance, "onebot:40000")
    assert eng["last_shared_at"] >= now[0]

    # Extended cooldown (45m * 1.35 = 60.75m after lazy ignore) blocks at +3600s;
    # past cooldown (+4000s), low battery (charge=10 -> ~16.7 < SOCIAL_LOW) blocks immediate enqueue
    async with store.transaction():
        await store.db.execute(
            "UPDATE world_social_battery SET charge=? WHERE id=1", (SOCIAL_LOW - 20.0,)
        )
    cd_blocked = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="红石电梯2.0",
        summary="更省材料的静音红石电梯",
        ref="BV1ELEVATOR2",
        novelty=0.6,
        now=now[0] + 3600,
    )
    g_cd = next(h for h in cd_blocked if h["target_scope"] == "onebot:40000")
    assert g_cd["enqueued"] is False
    assert g_cd["queued_reason"] == "cooldown"

    low_bat = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="红石电梯3.0",
        summary="超级省材料的静音红石电梯",
        ref="BV1ELEVATOR3",
        novelty=0.6,
        now=now[0] + 4000,
    )
    g_low = next(h for h in low_bat if h["target_scope"] == "onebot:40000")
    assert g_low["enqueued"] is False
    assert g_low["queued_reason"] == "social_battery_low"


# ---------------------------------------------------------------------------
# 7. End-to-End Wiring Smoke Test with REAL OwnerMemoryStore (Pillar B + C)
# ---------------------------------------------------------------------------


async def test_integration_with_real_owner_memory_and_dual_memory(settings, store):
    now = [_ts(16, 0)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000"})

    owner_store = OwnerMemoryStore(svc.s, clock=lambda: now[0])
    await owner_store.initialize()
    try:
        await owner_store.record(
            source="owner_chat",
            topic="胶片摄影",
            text="BOISER最近迷上了中画幅胶片摄影和哈苏相机",
            entities=("胶片摄影", "哈苏"),
            now=now[0] - 600,
        )

        # Group 40000 has NO memories -> only Owner should resonate!
        resonance = ShareResonanceEngine(
            svc,
            embedder=None,
            owner_memory=owner_store,
            dual_memory=svc.sessions.dual,
            clock=lambda: now[0],
            config=ResonanceConfig(owner_threshold=0.35),
        )
        await resonance.initialize()

        hits = await resonance.on_public_experience(
            source="bilibili_surf",
            event_type="bili_video_watched",
            title="哈苏中画幅胶片摄影实拍体验",
            summary="用哈苏中画幅胶片机扫街拍日落",
            ref="BV1HASSELBLAD",
            novelty=0.55,
            now=now[0],
        )
        assert len(hits) == 1
        assert hits[0]["target_scope"] == "owner:20000"
        assert hits[0]["is_owner"] is True
        assert hits[0]["enqueued"] is True
    finally:
        await owner_store.close()


# ---------------------------------------------------------------------------
# 8. Legacy pending_shares Migration & Idempotent Re-Init
# ---------------------------------------------------------------------------


@pytest.mark.sqlite_durable
async def test_legacy_pending_shares_schema_migration_and_idempotent_init(settings, store):
    now = [_ts(15, 0)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000"})

    # Simulate pre-migration legacy pending_shares table (NO topic_key / source_event_id columns)
    async with store.transaction():
        await store.db.execute("DROP TABLE IF EXISTS pending_shares")
        await store.db.execute(
            """
            CREATE TABLE pending_shares (
              id TEXT PRIMARY KEY,
              dedupe_key TEXT UNIQUE,
              target_scope TEXT NOT NULL,
              is_owner INTEGER NOT NULL DEFAULT 0 CHECK(is_owner IN (0,1)),
              status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','delivered','expired','dismissed')),
              score REAL NOT NULL DEFAULT 0.0,
              novelty REAL NOT NULL DEFAULT 0.5,
              created_at REAL NOT NULL,
              expires_at REAL NOT NULL,
              delivered_at REAL,
              payload_blob BLOB NOT NULL
            )
            """
        )
        legacy_id = "legacy-share-001"
        legacy_payload = {
            "experience": {
                "source": "bilibili_surf",
                "event_type": "bili_video_watched",
                "title": "旧版见闻标题",
                "summary": "旧版加密数据内容",
                "ref": "BV1LEGACY001",
            },
            "memories": [
                {
                    "id": "m-old",
                    "source": "chronicle",
                    "topic": "旧话题",
                    "text": "群里聊过的旧话题",
                    "score": 0.85,
                    "entities": ["旧话题"],
                }
            ],
            "impulse": 0.78,
        }
        sealed = store.vault.seal(_seal_context("onebot:40000", legacy_id), legacy_payload)
        await store.db.execute(
            "INSERT INTO pending_shares("
            "id, dedupe_key, target_scope, is_owner, status, score, novelty, "
            "created_at, expires_at, delivered_at, payload_blob"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                legacy_id,
                "legacy-dedupe-001",
                "onebot:40000",
                0,
                "pending",
                0.78,
                0.6,
                now[0] - 60,
                now[0] + 3600,
                None,
                sealed,
            ),
        )

    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "m-new",
                    "source": "chronicle",
                    "topic": "钻石矿",
                    "text": "群里聊过一起挖钻石",
                    "score": 0.90,
                    "entities": ["钻石"],
                }
            ]
        }
    )
    resonance = ShareResonanceEngine(svc, dual_memory=dual_mem, clock=lambda: now[0])
    await resonance.initialize()

    # Verify new columns and indexes exist after migration
    cols = {r["name"] for r in await store.all("PRAGMA table_info(pending_shares)")}
    assert {"topic_key", "source_event_id"} <= cols
    indexes = {
        r["name"]
        for r in await store.all(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='pending_shares'"
        )
    }
    assert "idx_pending_shares_topic_owner_status" in indexes
    assert "idx_pending_shares_event_owner_status" in indexes

    # Existing encrypted legacy row decrypts cleanly with default "" topic_key & source_event_id
    loaded_legacy = await resonance.load_share_for_scope(legacy_id, "onebot:40000", now=now[0])
    assert loaded_legacy is not None
    assert loaded_legacy["topic_key"] == ""
    assert loaded_legacy["source_event_id"] == ""
    assert loaded_legacy["experience"]["ref"] == "BV1LEGACY001"

    ctx_legacy = await resonance.pending_for_context("onebot:40000", now=now[0])
    assert any(item["id"] == legacy_id and item["topic_key"] == "" for item in ctx_legacy)

    # Re-running initialize() is strictly idempotent
    resonance.ready = False
    await resonance.initialize()

    # Newly written share populates topic_key & source_event_id in both columns and unsealed bundle
    res = await resonance.on_public_experience(
        source="minecraft",
        event_type="mc_rare_find",
        title="挖到钻石矿啦",
        summary="在深板岩层发现一片钻石矿",
        ref="evt-dia-1",
        novelty=0.8,
        now=now[0],
        topic_key="mc:mc_rare_find:diamond_ore",
        source_event_id="evt-dia-1",
    )
    grp_hit = next(item for item in res if item["target_scope"] == "onebot:40000")
    loaded_new = await resonance.load_share_for_scope(
        grp_hit["share_id"], "onebot:40000", now=now[0]
    )
    assert loaded_new is not None
    assert loaded_new["topic_key"] == store.vault.digest(
        "share-resonance-topic", "mc:mc_rare_find:diamond_ore"
    )
    assert loaded_new["source_event_id"] == "evt-dia-1"

    integrity = await store.one("PRAGMA integrity_check")
    assert integrity is not None and integrity[0] == "ok"


# ---------------------------------------------------------------------------
# 9. Cross-Group Top-1 Winner-Takes-All, can_now Priority & Owner Independence
# ---------------------------------------------------------------------------


async def test_top1_winner_takes_all_owner_independence_and_can_now_priority(settings, store):
    now = [_ts(15, 0)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000", "50000"})

    owner_mem = _SpyOwnerMemory(
        [
            {
                "id": "om-dia",
                "source": "owner_chat",
                "topic": "钻石和探索",
                "text": "BOISER一直想看哈基米挖钻石",
                "score": 0.85,
                "entities": ["钻石"],
            }
        ]
    )
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "g40-hi",
                    "source": "chronicle",
                    "topic": "高分群记忆",
                    "text": "群A大家聊过钻石矿和红石",
                    "score": 0.92,
                    "entities": ["钻石"],
                }
            ],
            "onebot:50000": [
                {
                    "id": "g50-mid",
                    "source": "chronicle",
                    "topic": "次高分群记忆",
                    "text": "群B也聊过钻石矿",
                    "score": 0.72,
                    "entities": ["钻石"],
                }
            ],
        }
    )
    resonance = ShareResonanceEngine(
        svc,
        owner_memory=owner_mem,
        dual_memory=dual_mem,
        clock=lambda: now[0],
    )
    await resonance.initialize()

    # Subtest A: Group 50000 is active (can_now=True), Group 40000 is quiet (can_now=False)
    # Subtest A: Group 50000 is active (can_now=True), Group 40000 is quiet (can_now=False),
    # and Owner is also can_now=True (higher margin). Unified Top-1 picks ONLY ONE target globally!
    # First put Owner on cooldown so Group 50000 vs Group 40000 can_now priority is isolated:
    await resonance.record_shared("owner:20000", now=now[0] - 60)
    _seed_active_group(svc, "50000", now[0])
    res_a = await resonance.on_public_experience(
        source="minecraft",
        event_type="mc_rare_find",
        title="挖到钻石矿",
        summary="在矿洞里挖到钻石矿脉",
        ref="evt-1",
        novelty=0.8,
        now=now[0],
        topic_key="mc:mc_rare_find:diamond_ore",
        source_event_id="evt-1",
    )
    scopes_a = {r["target_scope"] for r in res_a}
    assert scopes_a == {"onebot:50000"}
    g50 = res_a[0]
    assert g50["enqueued"] is True
    assert g50["intent_id"]
    assert await resonance.pending_for_context("onebot:40000", now=now[0]) == []
    assert await resonance.pending_for_context("owner:20000", now=now[0]) == []

    # Active pending on Group 50000 blocks ALL audiences (Group 40000 AND Owner!) from duplicating
    # the same topic_key!
    _seed_active_group(svc, "40000", now[0] + 30)
    res_dup = await resonance.on_public_experience(
        source="minecraft",
        event_type="mc_rare_find",
        title="又挖到钻石矿",
        summary="附近又挖到几颗钻石",
        ref="evt-2",
        novelty=0.8,
        now=now[0] + 30,
        topic_key="mc:mc_rare_find:diamond_ore",
        source_event_id="evt-2",
    )
    assert res_dup == []

    # Subtest B: When NO group can receive now and Owner is on cooldown, Top-1 picks the
    # highest-margin candidate warm (Group 40000 impulse 0.92-0.54=0.38 vs Owner 0.85-0.42=0.43 ->
    # test with Owner memory cleared or lower score so Group 40000 wins warm cleanly)
    svc.hot.rings.clear()
    owner_mem.hits[0]["score"] = 0.65  # Owner margin = 0.72*0.65+0.28*0.75-0.42 = 0.258 < G40 0.332
    res_warm = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="红石自动分类机教程",
        summary="一个超省空间的红石分类机设计",
        ref="BV1SORT0001",
        novelty=0.75,
        now=now[0] + 60,
        topic_key="bili:BV1SORT0001",
        source_event_id="evt-sort-1",
    )
    assert len(res_warm) == 1
    assert res_warm[0]["target_scope"] == "onebot:40000"
    assert res_warm[0]["enqueued"] is False
    assert res_warm[0]["queued_reason"] == "group_inactive"
    assert len(await resonance.pending_for_context("onebot:40000", now=now[0] + 60)) == 1
    assert all(
        item["experience"]["ref"] != "BV1SORT0001"
        for item in await resonance.pending_for_context("onebot:50000", now=now[0] + 60)
    )
    assert all(
        item["experience"]["ref"] != "BV1SORT0001"
        for item in await resonance.pending_for_context("owner:20000", now=now[0] + 60)
    )

    # Subtest C: Concurrent on_public_experience calls on the same new topic persist ONLY ONE row
    # globally across all audiences (Owner + Groups).
    _seed_active_group(svc, "40000", now[0] + 120)
    _seed_active_group(svc, "50000", now[0] + 120)
    c1, c2 = await asyncio.gather(
        resonance.on_public_experience(
            source="bilibili_surf",
            event_type="bili_video_watched",
            title="并发测试视频",
            summary="同时到达的两条同话题事件",
            ref="BV1RACE0001",
            novelty=0.75,
            now=now[0] + 120,
            topic_key="bili:BV1RACE0001",
            source_event_id="evt-race-1",
        ),
        resonance.on_public_experience(
            source="bilibili_surf",
            event_type="bili_video_watched",
            title="并发测试视频",
            summary="同时到达的两条同话题事件",
            ref="BV1RACE0001",
            novelty=0.75,
            now=now[0] + 120,
            topic_key="bili:BV1RACE0001",
            source_event_id="evt-race-2",
        ),
    )
    race_topic = store.vault.digest("share-resonance-topic", "bili:BV1RACE0001")
    race_rows = await store.all(
        "SELECT id, target_scope FROM pending_shares WHERE topic_key=?",
        (race_topic,),
    )
    assert len(race_rows) == 1
    assert len(c1 + c2) == 1


# ---------------------------------------------------------------------------
# 10. TTL Rules, 6h Group Topic Cooldown & UNIQUE(dedupe_key) Recovery
# ---------------------------------------------------------------------------


async def test_ttl_rules_group_topic_cooldown_and_dedupe_recovery(settings, store):
    now = [_ts(10, 0)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000", "50000"})

    owner_mem = _SpyOwnerMemory(
        [
            {
                "id": "om-1",
                "source": "owner_chat",
                "topic": "远古残骸",
                "text": "BOISER想看下界找远古残骸",
                "score": 0.85,
                "entities": ["远古残骸"],
            }
        ]
    )
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "g40-1",
                    "source": "chronicle",
                    "topic": "远古残骸",
                    "text": "群A聊过下界远古残骸",
                    "score": 0.90,
                    "entities": ["远古残骸"],
                }
            ],
            "onebot:50000": [
                {
                    "id": "g50-1",
                    "source": "chronicle",
                    "topic": "远古残骸",
                    "text": "群B也聊过下界远古残骸",
                    "score": 0.80,
                    "entities": ["远古残骸"],
                }
            ],
        }
    )
    resonance = ShareResonanceEngine(
        svc, owner_memory=owner_mem, dual_memory=dual_mem, clock=lambda: now[0]
    )
    await resonance.initialize()

    # Verify TTL calculation rules (with Owner on cooldown or testing winning target directly):
    # 1) novelty < 0.70 without ttl_seconds -> routine_share_ttl_seconds (6h)
    r_routine = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="patrol_summary",
        title="普通日常巡逻见闻",
        summary="今天逛了一圈 B 站",
        ref="routine-1",
        novelty=0.55,
        now=now[0],
        topic_key="routine:daily:1",
    )
    assert len(r_routine) == 1
    row_routine = await resonance.load_share_for_scope(
        r_routine[0]["share_id"], r_routine[0]["target_scope"], now=now[0]
    )
    assert row_routine is not None
    assert row_routine["expires_at"] == pytest.approx(now[0] + 6 * 3600.0)

    # 2) novelty >= 0.70 without ttl_seconds -> share_ttl_seconds (24h)
    r_high = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="高价值视频见闻",
        summary="超级重磅实机预告",
        ref="high-1",
        novelty=0.70,
        now=now[0],
        topic_key="high:video:1",
    )
    assert len(r_high) == 1
    row_high = await resonance.load_share_for_scope(
        r_high[0]["share_id"], r_high[0]["target_scope"], now=now[0]
    )
    assert row_high is not None
    assert row_high["expires_at"] == pytest.approx(now[0] + 24 * 3600.0)

    # 3) explicit ttl_seconds (>0) clamped at min 60s
    r_custom = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="patrol_summary",
        title="极短自定义TTL测试",
        summary="测试自定义 TTL 下限钳位",
        ref="custom-1",
        novelty=0.80,
        now=now[0],
        topic_key="custom:ttl:1",
        ttl_seconds=15.0,
    )
    assert len(r_custom) == 1
    row_custom = await resonance.load_share_for_scope(
        r_custom[0]["share_id"], r_custom[0]["target_scope"], now=now[0]
    )
    assert row_custom is not None
    assert row_custom["expires_at"] == pytest.approx(now[0] + 60.0)

    # Expired row does NOT permanently lock UNIQUE(dedupe_key): fresh event at +120s succeeds!
    r_custom_after_exp = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="patrol_summary",
        title="过期后同名话题新见闻",
        summary="过期后应允许新入库",
        ref="custom-2",
        novelty=0.60,
        now=now[0] + 120.0,
        topic_key="custom:ttl:1",
        source_event_id="evt-custom-2",
    )
    assert len(r_custom_after_exp) == 1
    assert r_custom_after_exp[0]["created"] is True
    assert r_custom_after_exp[0]["share_id"] != r_custom[0]["share_id"]

    # Global 6h topic cooldown & UNIQUE(dedupe_key) recovery across ALL audiences (Owner + Groups):
    t0 = now[0] + 300.0
    # Put Owner on cooldown so Group wins
    await resonance.record_shared("owner:20000", now=t0 - 60.0)
    _seed_active_group(svc, "40000", t0)
    r_cd1 = await resonance.on_public_experience(
        source="minecraft",
        event_type="mc_rare_find",
        title="挖到远古残骸",
        summary="下界挖到远古残骸",
        ref="evt-deb-1",
        novelty=0.80,
        now=t0,
        topic_key="mc:mc_rare_find:ancient_debris",
        source_event_id="evt-deb-1",
    )
    assert len(r_cd1) == 1
    g_deb1 = r_cd1[0]
    assert g_deb1["target_scope"] == "onebot:40000"
    assert await resonance.mark_delivered(g_deb1["share_id"], now=t0 + 10.0) is True

    # +2 hours (inside 6h topic cooldown): ALL audiences (Groups AND Owner!) are blocked!
    t_within = t0 + 2 * 3600.0
    _seed_active_group(svc, "40000", t_within)
    _seed_active_group(svc, "50000", t_within)
    r_within = await resonance.on_public_experience(
        source="minecraft",
        event_type="mc_rare_find",
        title="又挖到远古残骸",
        summary="两小时后再次挖到远古残骸",
        ref="evt-deb-2",
        novelty=0.80,
        now=t_within,
        topic_key="mc:mc_rare_find:ancient_debris",
        source_event_id="evt-deb-2",
    )
    assert r_within == []

    # +7 hours (past 6h cooldown): same group 40000 can receive fresh row cleanly (no UNIQUE lock!)
    # while SAME source_event_id ("evt-deb-1") remains PERMANENTLY blocked even after 7+ hours!
    t_after = t0 + 7 * 3600.0
    await resonance.record_shared("owner:20000", now=t_after - 60.0)
    _seed_active_group(svc, "40000", t_after)
    r_same_ev_late = await resonance.on_public_experience(
        source="minecraft",
        event_type="mc_rare_find",
        title="挖到远古残骸",
        summary="7小时后同一事件绝不重复",
        ref="evt-deb-1",
        novelty=0.80,
        now=t_after,
        topic_key="mc:mc_rare_find:ancient_debris",
        source_event_id="evt-deb-1",
    )
    assert r_same_ev_late == []

    r_after = await resonance.on_public_experience(
        source="minecraft",
        event_type="mc_rare_find",
        title="晚上又挖到远古残骸",
        summary="超过冷却期后的新发现",
        ref="evt-deb-3",
        novelty=0.80,
        now=t_after,
        topic_key="mc:mc_rare_find:ancient_debris",
        source_event_id="evt-deb-3",
    )
    assert len(r_after) == 1
    g_after = r_after[0]
    assert g_after["created"] is True
    assert g_after["target_scope"] == "onebot:40000"
    assert g_after["share_id"] != g_deb1["share_id"]

    # Historical delivered row from t0 remains intact and readable via include_delivered=True
    old_delivered = await resonance.load_share_for_scope(
        g_deb1["share_id"], "onebot:40000", now=t_after, include_delivered=True
    )
    assert old_delivered is not None and old_delivered["status"] == "delivered"


# ---------------------------------------------------------------------------
# 11. mark_delivered Cascade Dismiss, dismiss_group_shares_for_event & In-Flight Race
# ---------------------------------------------------------------------------


async def test_mark_delivered_cascade_and_dismiss_group_shares_for_event(settings, store):
    now = [_ts(15, 0)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000", "50000"})

    owner_mem = _SpyOwnerMemory(
        [
            {
                "id": "om-1",
                "source": "owner_chat",
                "topic": "丝之歌",
                "text": "BOISER在等丝之歌",
                "score": 0.90,
                "entities": ["丝之歌"],
            }
        ]
    )
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "g40-1",
                    "source": "chronicle",
                    "topic": "丝之歌",
                    "text": "群A聊过丝之歌",
                    "score": 0.88,
                    "entities": ["丝之歌"],
                }
            ],
            "onebot:50000": [
                {
                    "id": "g50-1",
                    "source": "chronicle",
                    "topic": "丝之歌",
                    "text": "群B也聊过丝之歌",
                    "score": 0.84,
                    "entities": ["丝之歌"],
                }
            ],
        }
    )
    # Use max_targets_per_topic=3, max_group_targets_per_topic=2 to intentionally seed
    # multi-audience pending rows (Owner + Group A + Group B)
    resonance = ShareResonanceEngine(
        svc,
        owner_memory=owner_mem,
        dual_memory=dual_mem,
        clock=lambda: now[0],
        config=ResonanceConfig(max_targets_per_topic=3, max_group_targets_per_topic=2),
    )
    await resonance.initialize()

    # 1) mark_delivered on Group 40000 cascade-dismisses BOTH Group 50000 AND Owner!
    hits1 = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="丝之歌发售预告片",
        summary="丝之歌新PV发布",
        ref="BV1CASCADE1",
        novelty=0.80,
        now=now[0],
        topic_key="bili:BV1CASCADE1",
        source_event_id="evt-cas-1",
    )
    by_scope1 = {h["target_scope"]: h for h in hits1}
    assert {"owner:20000", "onebot:40000", "onebot:50000"} == set(by_scope1)

    assert await resonance.mark_delivered(by_scope1["onebot:40000"]["share_id"], now=now[0]) is True
    # Sibling Group 50000 AND Owner are now dismissed; calling mark_delivered on them returns False
    g50_row = await store.one(
        "SELECT status FROM pending_shares WHERE id=?", (by_scope1["onebot:50000"]["share_id"],)
    )
    assert g50_row["status"] == "dismissed"
    assert (
        await resonance.mark_delivered(by_scope1["onebot:50000"]["share_id"], now=now[0] + 1)
        is False
    )
    owner_row = await store.one(
        "SELECT status FROM pending_shares WHERE id=?", (by_scope1["owner:20000"]["share_id"],)
    )
    assert owner_row["status"] == "dismissed"

    # 1b) Conversely, mark_delivered on Owner cascade-dismisses sibling Group 40000 & Group 50000!
    hits1b = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="汉斯季默终末地专访",
        summary="汉斯季默谈星空与工业配乐",
        ref="BV1ZIMMER01",
        novelty=0.80,
        now=now[0] + 5,
        topic_key="bili:BV1ZIMMER01",
        source_event_id="evt-zimmer-1",
    )
    by_scope1b = {h["target_scope"]: h for h in hits1b}
    assert {"owner:20000", "onebot:40000", "onebot:50000"} == set(by_scope1b)
    assert (
        await resonance.mark_delivered(by_scope1b["owner:20000"]["share_id"], now=now[0] + 6)
        is True
    )
    for gscope in ("onebot:40000", "onebot:50000"):
        grow = await store.one(
            "SELECT status FROM pending_shares WHERE id=?", (by_scope1b[gscope]["share_id"],)
        )
        assert grow["status"] == "dismissed"

    # 2) dismiss_group_shares_for_event matches by source_event_id, raw/digested topic_key,
    #    (source, ref), and (source, title) across ALL audiences (Owner + Groups)!
    async def _seed_pair(ref: str, title: str, topic: str, event_id: str) -> dict[str, str]:
        res = await resonance.on_public_experience(
            source="bilibili_surf",
            event_type="bili_video_watched",
            title=title,
            summary=f"关于 {title} 的公开分享",
            ref=ref,
            novelty=0.80,
            now=now[0] + 10,
            topic_key=topic,
            source_event_id=event_id,
        )
        return {h["target_scope"]: h["share_id"] for h in res}

    p_ev = await _seed_pair("BV1EV1", "按事件ID核销", "bili:BV1EV1", "evt-match-ev")
    assert await resonance.dismiss_group_shares_for_event(source_event_id="evt-match-ev") == 3
    assert await resonance.load_share_for_scope(p_ev["owner:20000"], "owner:20000") is None
    assert await resonance.load_share_for_scope(p_ev["onebot:40000"], "onebot:40000") is None

    p_raw_t = await _seed_pair("BV1RT1", "按原始topic核销", "bili:BV1RT1", "evt-rt-1")
    assert await resonance.dismiss_group_shares_for_event(topic_key="bili:BV1RT1") == 3
    assert await resonance.load_share_for_scope(p_raw_t["owner:20000"], "owner:20000") is None

    p_dig_t = await _seed_pair("BV1DT1", "按摘要topic核销", "bili:BV1DT1", "evt-dt-1")
    digested = store.vault.digest("share-resonance-topic", "bili:BV1DT1")
    assert await resonance.dismiss_group_shares_for_event(topic_key=digested) == 3
    assert await resonance.load_share_for_scope(p_dig_t["owner:20000"], "owner:20000") is None

    p_ref = await _seed_pair("BV1REF1", "按来源与ref核销", "bili:BV1REF1", "evt-ref-1")
    # Wrong source must NOT dismiss
    assert await resonance.dismiss_group_shares_for_event(source="minecraft", ref="BV1REF1") == 0
    assert (
        await resonance.dismiss_group_shares_for_event(source="bilibili_surf", ref="BV1REF1") == 3
    )
    assert await resonance.load_share_for_scope(p_ref["owner:20000"], "owner:20000") is None

    p_title = await _seed_pair("BV1TTL1", "按来源与标题核销", "bili:BV1TTL1", "evt-ttl-1")
    assert (
        await resonance.dismiss_group_shares_for_event(
            source="bilibili_surf", title="按来源与标题核销"
        )
        == 3
    )
    assert await resonance.load_share_for_scope(p_title["owner:20000"], "owner:20000") is None

    # 3) In-flight self-dismissal race (apply_receipts -> dismiss_group_shares_for_event runs
    #    before social_speak -> mark_delivered): loaded share STILL promotes to delivered!
    p_race = await _seed_pair("BV1RACE9", "并发回执核销测试", "bili:BV1RACE9", "evt-race-9")
    loaded_g40 = await resonance.load_share_for_scope(
        p_race["onebot:40000"], "onebot:40000", now=now[0] + 20
    )
    assert loaded_g40 is not None
    # Simulate outgoing.apply_receipts firing dismiss_group_shares_for_event first
    dismissed_n = await resonance.dismiss_group_shares_for_event(
        source_event_id="evt-race-9",
        source="bilibili_surf",
        ref="BV1RACE9",
        title="并发回执核销测试",
        now=now[0] + 21,
    )
    assert dismissed_n == 3
    # Simulate social_speak immediately calling mark_delivered on Group 40000's share
    assert await resonance.mark_delivered(p_race["onebot:40000"], now=now[0] + 22) is True
    delivered_g40 = await resonance.load_share_for_scope(
        p_race["onebot:40000"], "onebot:40000", now=now[0] + 22, include_delivered=True
    )
    assert delivered_g40 is not None
    assert delivered_g40["status"] == "delivered"
    assert delivered_g40["delivered_at"] == pytest.approx(now[0] + 22)
    eng_40 = await _read_engagement(resonance, "onebot:40000")
    assert eng_40["last_shared_at"] == pytest.approx(now[0] + 22)
    # Idempotent: second mark_delivered returns False; unloaded Group 50000 & Owner stay dismissed
    assert await resonance.mark_delivered(p_race["onebot:40000"], now=now[0] + 23) is False
    assert await resonance.mark_delivered(p_race["onebot:50000"], now=now[0] + 23) is False
    assert await resonance.mark_delivered(p_race["owner:20000"], now=now[0] + 23) is False


# ---------------------------------------------------------------------------
# 12. pop_due_shares Preflight (group_inactive / filters) & Cross-Group Guard
# ---------------------------------------------------------------------------


async def test_pop_due_shares_preflight_blocks_inactive_and_dedupes_legacy_rows(settings, store):
    now = [_ts(15, 0)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000", "50000"})

    owner_mem = _SpyOwnerMemory(
        [
            {
                "id": "om-due",
                "source": "owner_chat",
                "topic": "星露谷",
                "text": "BOISER也喜欢星露谷物语",
                "score": 0.88,
                "entities": ["星露谷"],
            }
        ]
    )
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "g40-due",
                    "source": "chronicle",
                    "topic": "星露谷",
                    "text": "群A聊过星露谷更新",
                    "score": 0.90,
                    "entities": ["星露谷"],
                }
            ],
            "onebot:50000": [
                {
                    "id": "g50-due",
                    "source": "chronicle",
                    "topic": "星露谷",
                    "text": "群B也聊过星露谷更新",
                    "score": 0.82,
                    "entities": ["星露谷"],
                }
            ],
        }
    )
    # Seed legacy multi-audience warm rows while both groups are quiet and Owner is on cooldown
    resonance = ShareResonanceEngine(
        svc,
        owner_memory=owner_mem,
        dual_memory=dual_mem,
        clock=lambda: now[0],
        config=ResonanceConfig(max_targets_per_topic=3, max_group_targets_per_topic=2),
    )
    await resonance.initialize()
    await resonance.record_shared("owner:20000", now=now[0] - 60)

    hits = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="星露谷1.7新农场演示",
        summary="星露谷新版本预告",
        ref="BV1STARDEW1",
        novelty=0.80,
        now=now[0],
        topic_key="bili:BV1STARDEW1",
        source_event_id="evt-sdv-1",
    )
    by_scope = {h["target_scope"]: h for h in hits}
    assert by_scope["owner:20000"]["enqueued"] is False
    assert by_scope["onebot:40000"]["enqueued"] is False
    assert by_scope["onebot:40000"]["queued_reason"] == "group_inactive"
    assert by_scope["onebot:50000"]["enqueued"] is False
    assert by_scope["onebot:50000"]["queued_reason"] == "group_inactive"

    # Subtest A: Repeated pop_due_shares on quiet groups creates ZERO tickets (no gated_skip churn)
    assert await resonance.pop_due_shares("onebot:40000", now=now[0] + 300) == []
    assert await resonance.pop_due_shares("onebot:40000", now=now[0] + 600) == []
    group_tickets = await store.one(
        "SELECT COUNT(*) FROM scheduled_intents "
        "WHERE target_scope IN ('onebot:40000','onebot:50000')"
    )
    assert group_tickets[0] == 0

    # Subtest B: filters.last_proactive_spoke and filters.speaking_state block with group_cooldown
    t_act = now[0] + 600
    grp40_msg = _seed_active_group(svc, "40000", t_act)
    svc.store.runtime.filters.note_proactive_spoke(grp40_msg, now=t_act - 300)
    eng40 = await _read_engagement(resonance, "onebot:40000")
    can_now, reason = await resonance._can_receive_now(
        "onebot:40000", grp40_msg, is_owner=False, engagement=eng40, now=t_act
    )
    assert (can_now, reason) == (False, "group_cooldown")
    assert await resonance.pop_due_shares("onebot:40000", now=t_act) == []
    svc.store.runtime.filters.last_proactive_spoke.clear()

    svc.store.runtime.filters.spoke(grp40_msg)
    can_now2, reason2 = await resonance._can_receive_now(
        "onebot:40000", grp40_msg, is_owner=False, engagement=eng40, now=t_act
    )
    assert (can_now2, reason2) == (False, "group_cooldown")
    assert await resonance.pop_due_shares("onebot:40000", now=t_act) == []
    svc.store.runtime.filters.last_spoke.clear()

    # Subtest C: Minimal mock service WITHOUT hot ring still passes _can_receive_now
    mock_svc = SimpleNamespace(
        s=svc.s,
        store=svc.store,
        life_engine=svc.life_engine,
        world_state=svc.world_state,
        modules=svc.modules,
    )
    mock_res = ShareResonanceEngine(mock_svc, clock=lambda: t_act)
    can_mock, reason_mock = await mock_res._can_receive_now(
        "onebot:40000", grp40_msg, is_owner=False, engagement=eng40, now=t_act
    )
    assert (can_mock, reason_mock) == (True, "")

    # Subtest D: Both groups active (and Owner still on cooldown) -> pop_due_shares promotes
    # ONLY ONE target globally for same topic_key!
    _seed_active_group(svc, "50000", t_act)
    promoted = await resonance.pop_due_shares(now=t_act, limit=5)
    assert len(promoted) == 1
    assert promoted[0]["target_scope"] == "onebot:40000"

    # While Group 40000 has an active (unexpired) ticket, a follow-up pop_due_shares skips BOTH
    # Group 50000 AND Owner (even after Owner's 30m cooldown elapses at t_act + 1900s!)
    assert await resonance.pop_due_shares("onebot:50000", now=t_act + 60, limit=5) == []
    assert await resonance.pop_due_shares("owner:20000", now=t_act + 1900, limit=5) == []

    # Simulate Group 40000 delivered directly in DB (bypassing cascade) to verify pop_due_shares
    # detects delivered event and auto-dismisses BOTH residual Group 50000 AND Owner rows!
    async with store.transaction():
        await store.db.execute(
            "UPDATE pending_shares SET status='delivered', delivered_at=? WHERE id=?",
            (t_act + 90, by_scope["onebot:40000"]["share_id"]),
        )
    assert await resonance.pop_due_shares("onebot:50000", now=t_act + 120, limit=5) == []
    assert await resonance.pop_due_shares("owner:20000", now=t_act + 8 * 3600, limit=5) == []
    g50_after = await store.one(
        "SELECT status FROM pending_shares WHERE id=?", (by_scope["onebot:50000"]["share_id"],)
    )
    owner_after = await store.one(
        "SELECT status FROM pending_shares WHERE id=?", (by_scope["owner:20000"]["share_id"],)
    )
    assert g50_after["status"] == "dismissed"
    assert owner_after["status"] == "dismissed"


# ---------------------------------------------------------------------------
# 13. Verifier Hardening: Same-Ref Post-Cooldown Guard & Dismiss Edge Cases
# ---------------------------------------------------------------------------


async def test_same_ref_not_requeued_after_cooldown_and_dismiss_legacy_and_concurrency(
    settings, store
):
    now = [_ts(10, 0)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000", "50000"})

    owner_mem = _SpyOwnerMemory(
        [
            {
                "id": "om-1",
                "source": "owner_chat",
                "topic": "丝之歌",
                "text": "BOISER想看丝之歌视频",
                "score": 0.90,
                "entities": ["丝之歌"],
            }
        ]
    )
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "g40-1",
                    "source": "chronicle",
                    "topic": "丝之歌",
                    "text": "群A聊过丝之歌",
                    "score": 0.90,
                    "entities": ["丝之歌"],
                }
            ],
            "onebot:50000": [
                {
                    "id": "g50-1",
                    "source": "chronicle",
                    "topic": "丝之歌",
                    "text": "群B也聊过丝之歌",
                    "score": 0.85,
                    "entities": ["丝之歌"],
                }
            ],
        }
    )
    resonance = ShareResonanceEngine(
        svc, owner_memory=owner_mem, dual_memory=dual_mem, clock=lambda: now[0]
    )
    await resonance.initialize()

    # 1) Same ref (bvid) re-submitted AFTER 6h cooldown without a distinct source_event_id
    #    MUST NOT clear dedupe_key=NULL or re-insert a duplicate row (across ANY audience)!
    _seed_active_group(svc, "40000", now[0])
    first = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="丝之歌实机全流程",
        summary="丝之歌完整实机演示",
        ref="BV1SAMEVIDEO",
        novelty=0.80,
        now=now[0],
        topic_key="bili:BV1SAMEVIDEO",
    )
    assert len(first) == 1
    winner1 = first[0]
    assert await resonance.mark_delivered(winner1["share_id"], now=now[0] + 10) is True

    t_past_cd = now[0] + 8 * 3600.0
    _seed_active_group(svc, "40000", t_past_cd)
    dup_after_cd = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="丝之歌实机全流程",
        summary="丝之歌完整实机演示",
        ref="BV1SAMEVIDEO",
        novelty=0.80,
        now=t_past_cd,
        topic_key="bili:BV1SAMEVIDEO",
    )
    assert dup_after_cd == []
    # Verify dedupe_key on original delivered row was NOT nulled out
    orig_row = await store.one(
        "SELECT dedupe_key, status FROM pending_shares WHERE id=?", (winner1["share_id"],)
    )
    assert orig_row["dedupe_key"] is not None and orig_row["status"] == "delivered"

    # Contrast: empty ref on same semantic topic past cooldown DOES allow a fresh row
    empty_ref1 = await resonance.on_public_experience(
        source="minecraft",
        event_type="mc_rare_find",
        title="深板岩矿洞探险",
        summary="发现隐藏矿洞",
        ref="",
        novelty=0.80,
        now=now[0],
        topic_key="mc:mc_rare_find:deep_cave",
    )
    assert len(empty_ref1) == 1
    assert await resonance.mark_delivered(empty_ref1[0]["share_id"], now=now[0] + 5) is True
    empty_ref2 = await resonance.on_public_experience(
        source="minecraft",
        event_type="mc_rare_find",
        title="再次深板岩矿洞探险",
        summary="又发现一座隐藏矿洞",
        ref="",
        novelty=0.80,
        now=t_past_cd,
        topic_key="mc:mc_rare_find:deep_cave",
    )
    assert len(empty_ref2) == 1
    assert empty_ref2[0]["created"] is True
    assert empty_ref2[0]["share_id"] != empty_ref1[0]["share_id"]

    # 2) dismiss_group_shares_for_event fallback matches legacy migrated MC row where
    #    column source_event_id="" but sealed experience["ref"] == source_event_id!
    legacy_mc_id = "legacy-mc-share-99"
    legacy_mc_payload = {
        "experience": {
            "source": "minecraft",
            "event_type": "mc_rare_find",
            "title": "旧版挖到绿宝石矿",
            "summary": "山地群系发现绿宝石矿",
            "ref": "mc-evt-legacy-99",
        },
        "memories": [],
        "impulse": 0.80,
    }
    sealed = store.vault.seal(_seal_context("onebot:40000", legacy_mc_id), legacy_mc_payload)
    async with store.transaction():
        await store.db.execute(
            "INSERT INTO pending_shares("
            "id, dedupe_key, target_scope, is_owner, status, score, novelty, "
            "created_at, expires_at, delivered_at, topic_key, source_event_id, payload_blob"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                legacy_mc_id,
                "legacy-mc-dedupe-99",
                "onebot:40000",
                0,
                "pending",
                0.80,
                0.75,
                t_past_cd,
                t_past_cd + 3600,
                None,
                "",
                "",
                sealed,
            ),
        )
    # Wrong source must NOT match legacy ref fallback
    assert (
        await resonance.dismiss_group_shares_for_event(
            source_event_id="mc-evt-legacy-99",
            source="bilibili_surf",
            now=t_past_cd + 10,
        )
        == 0
    )
    # Matching source (with empty ref & title) dismisses legacy row via exp["ref"] == event_id
    assert (
        await resonance.dismiss_group_shares_for_event(
            source_event_id="mc-evt-legacy-99",
            source="minecraft",
            now=t_past_cd + 10,
        )
        == 1
    )
    leg_after = await store.one("SELECT status FROM pending_shares WHERE id=?", (legacy_mc_id,))
    assert leg_after["status"] == "dismissed"

    # 3) dismiss_group_shares_for_event only records IDs actually transitioned in its write tx
    #    (never marks a sibling row that was already cascade-dismissed concurrently!)
    multi_res = ShareResonanceEngine(
        svc,
        owner_memory=owner_mem,
        dual_memory=dual_mem,
        clock=lambda: t_past_cd,
        config=ResonanceConfig(max_targets_per_topic=3, max_group_targets_per_topic=2),
    )
    await multi_res.initialize()
    conc_hits = await multi_res.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="并发dismiss边界测试",
        summary="验证只记录真实被本次转成dismissed的ID",
        ref="BV1CONCDISMISS",
        novelty=0.80,
        now=t_past_cd + 20,
        topic_key="bili:BV1CONCDISMISS",
        source_event_id="evt-conc-dismiss",
    )
    by_s = {h["target_scope"]: h["share_id"] for h in conc_hits}
    g40_id = by_s["onebot:40000"]
    g50_id = by_s["onebot:50000"]
    # Pre-load g50 into _in_flight_loaded to ensure a mistakenly recorded g50 would be detectable
    assert await multi_res.load_share_for_scope(g50_id, "onebot:50000", now=t_past_cd + 25)

    # Intercept transaction entry once to simulate g50 flipping to 'dismissed' between read & tx
    orig_tx = store.transaction
    injected = {"done": False}

    class _RaceTx:
        def __init__(self) -> None:
            self._inner = orig_tx()

        async def __aenter__(self):
            res = await self._inner.__aenter__()
            if not injected["done"]:
                injected["done"] = True
                await store.db.execute(
                    "UPDATE pending_shares SET status='dismissed' WHERE id=?",
                    (g50_id,),
                )
            return res

        async def __aexit__(self, exc_type, exc, tb):
            return await self._inner.__aexit__(exc_type, exc, tb)

    store.transaction = _RaceTx  # type: ignore[method-assign]
    try:
        updated = await multi_res.dismiss_group_shares_for_event(
            source_event_id="evt-conc-dismiss",
            now=t_past_cd + 30,
        )
    finally:
        store.transaction = orig_tx  # type: ignore[method-assign]

    assert updated == 2  # owner + g40 dismissed; g50 was already dismissed before tx!
    assert g40_id in multi_res._recently_dismissed_by_event
    assert g50_id not in multi_res._recently_dismissed_by_event
    # Because g50 was NOT dismissed by dismiss_group_shares_for_event, mark_delivered(g50) is False!
    assert await multi_res.mark_delivered(g50_id, now=t_past_cd + 35) is False


# ---------------------------------------------------------------------------
# 14. Cross-Audience Burst Guard & Same-Scope In-Flight Ticket Suppression
# ---------------------------------------------------------------------------


async def test_same_scope_in_flight_burst_routes_second_video_without_duplication(settings, store):
    """Reproduces the 10:21 + 10:22 back-to-back Bilibili patrol burst on Owner DM + QQ Group."""
    now = [_ts(10, 21)]
    svc, _engine = await _make_service(settings, store, now_ref=now, groups={"40000"})

    owner_mem = _SpyOwnerMemory(
        [
            {
                "id": "om-b1",
                "source": "owner_chat",
                "topic": "视频幕后与配乐",
                "text": "BOISER喜欢看动画幕后与汉斯季默配乐访谈",
                "score": 0.72,
                "entities": ["汉斯季默", "幕后"],
            }
        ]
    )
    dual_mem = _SpyDualMemory(
        {
            "onebot:40000": [
                {
                    "id": "g40-b1",
                    "source": "chronicle",
                    "topic": "终末地配乐",
                    "text": "群里聊过明日方舟终末地和汉斯季默主题曲",
                    "score": 0.90,
                    "entities": ["终末地", "汉斯季默"],
                }
            ]
        }
    )
    resonance = ShareResonanceEngine(
        svc, owner_memory=owner_mem, dual_memory=dual_mem, clock=lambda: now[0]
    )
    await resonance.initialize()

    # Video 1 at 10:21 (Group 40000 is quiet -> Owner wins & enqueues; Group gets NO row)
    r1 = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="7秒半的视频做1年?陶阿狗君的幕后有多离谱?",
        summary="陶阿狗君动画幕后",
        ref="BV1Ci1Az5EsP",
        novelty=0.62,
        now=now[0],
        topic_key="bili:BV1Ci1Az5EsP",
        source_event_id="evt-tao-1",
    )
    assert len(r1) == 1
    assert r1[0]["target_scope"] == "owner:20000"
    assert r1[0]["enqueued"] is True
    assert await resonance.pending_for_context("onebot:40000", now=now[0]) == []

    # Video 2 at 10:22 (70s later): Owner already has an in-flight resonance ticket ->
    # Owner is blocked by ticket_in_flight, so Hans Zimmer routes warmly to Group 40000 ONLY!
    r2 = await resonance.on_public_experience(
        source="bilibili_surf",
        event_type="bili_video_watched",
        title="主题曲制作幕后专访:汉斯·季默|星空与工业",
        summary="明日方舟终末地汉斯季默专访",
        ref="BV1Rs13z9ECY",
        novelty=0.62,
        now=now[0] + 70,
        topic_key="bili:BV1Rs13z9ECY",
        source_event_id="evt-zimmer-1",
    )
    assert len(r2) == 1
    assert r2[0]["target_scope"] == "onebot:40000"
    assert r2[0]["enqueued"] is False
    assert r2[0]["queued_reason"] == "group_inactive"
    # Owner did NOT get spammed with a second ticket 1 minute later
    owner_tickets = await store.one(
        "SELECT COUNT(*) FROM scheduled_intents "
        "WHERE target_scope='owner:20000' AND origin='resonance'"
    )
    assert owner_tickets[0] == 1
    # And Group 40000 did NOT get a duplicate row for Video 1
    grp_pending = await resonance.pending_for_context("onebot:40000", now=now[0] + 70)
    assert [item["experience"]["ref"] for item in grp_pending] == ["BV1Rs13z9ECY"]
