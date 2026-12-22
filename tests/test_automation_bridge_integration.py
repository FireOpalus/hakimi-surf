"""End-to-end integration tests wiring AutomationBridge, PatrolDiary, McPlayBrain, and Admin API."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hakimi.automation_bridge import INBOX_FILENAME, INBOX_SLOT, AutomationBridge
from hakimi.bili_drafts import MAX_DRAFT_TEXT_CHARS, MAX_PENDING_DRAFTS
from tests.helpers.mc_play_brain import (
    NOW,
    connect_mc_plugin_on_bus,
    connected_snapshot,
    make_mc_node_transport,
)
from tests.helpers.mc_play_brain import (
    brain_bus_env as brain_bus_env,
)
from tests.test_admin import admin_api as admin_api
from tests.test_automation_bridge import InMemoryAutomationDrive

SHANGHAI = ZoneInfo("Asia/Shanghai")


@pytest.mark.asyncio
async def test_e2e_poll_inbox_dispatches_to_patrol_diary_and_mc_play_brain_over_real_plugin_bus(
    brain_bus_env: Any,
) -> None:
    """Verify AutomationBridge -> PatrolDiary.apply_external_summary + PluginBus -> McPlayBrain."""
    _app, svc, bus, gw = brain_bus_env
    svc.node_transport = make_mc_node_transport()

    drive = InMemoryAutomationDrive()
    bridge = AutomationBridge(
        svc,
        drive=drive,
        diary=svc.diary,
        event_ledger=svc.event_ledger,
        clock=lambda: NOW,
    )
    await bridge.initialize()
    await bridge.update_config(
        automation_bridge_enabled=True,
        automation_diary_skip_paid_llm=True,
    )

    day = datetime.fromtimestamp(NOW, SHANGHAI).date().isoformat()
    await svc.diary.patrol(
        "e2e-patrol-1", "今天在 B 站看了一期红石自动分拣机原理视频", now=NOW - 3600
    )

    # With automation_diary_skip_paid_llm=True, local prepare_due must NOT pay for LLM summary.
    gw.screen_calls.clear()
    gw.generate_calls.clear()
    await svc.diary.prepare_due(now=NOW, force=True)
    assert gw.screen_calls == []
    assert gw.generate_calls == []
    assert await svc.store.one("SELECT status FROM roaming_summaries WHERE day=?", (day,)) is None

    # Drive inbox delivers both a diary_summary and an mc_strategy item.
    inbox_payload = {
        "schema_version": 1,
        "updated_at": datetime.fromtimestamp(NOW, SHANGHAI).isoformat(timespec="seconds"),
        "items": [
            {
                "kind": "diary_summary",
                "id": f"e2e-diary-{day}-v1",
                "day": day,
                "summary": "今天学习了红石自动分拣机的漏斗锁存思路，准备明天在方块世界实践。",
                "highlights": ["B站研学：红石分拣机", "规划次日MC营地升级"],
                "created_at": datetime.fromtimestamp(NOW, SHANGHAI).isoformat(timespec="seconds"),
            },
            {
                "kind": "mc_strategy",
                "id": f"e2e-mc-{day}-v1",
                "day": day,
                "title": "河岸营地铁装筹备",
                "objective": "优先用acquire筹齐铁镐与火把，并在河岸坐标建营地箱",
                "steps": [
                    "使用acquire制作iron_pickaxe与shield",
                    "下矿Y=16采集iron_ore与coal",
                    "返回河岸营地放置chest并插满torch",
                ],
                "materials": {
                    "iron_ingot": 16,
                    "torch": 24,
                    "oak_log": 16,
                },
                "target_pos": {"x": 88, "y": 64, "z": -32, "dimension": "overworld"},
                "ttl_hours": 36,
                "created_at": datetime.fromtimestamp(NOW, SHANGHAI).isoformat(timespec="seconds"),
            },
        ],
    }
    drive.put_raw(
        INBOX_SLOT,
        INBOX_FILENAME,
        json.dumps(inbox_payload, ensure_ascii=False).encode("utf-8"),
    )

    poll_res = await bridge.poll_inbox(now=NOW)
    assert poll_res["status"] == "processed"
    assert poll_res["applied"] == 2
    assert poll_res["rejected"] == 0
    assert poll_res["failed"] == 0
    assert len(gw.screen_calls) == 2
    assert all(
        c["kwargs"].get("purpose") == "source" and c["kwargs"].get("budget_lane") == "patrol"
        for c in gw.screen_calls
    )
    assert gw.generate_calls == []

    # 1. Verify PatrolDiary.apply_external_summary committed & rendered cleanly.
    sum_row = await svc.store.one("SELECT status FROM roaming_summaries WHERE day=?", (day,))
    assert sum_row is not None and sum_row["status"] == "done"
    pub_row = await svc.store.one("SELECT 1 FROM roaming_public_summaries WHERE day=?", (day,))
    assert pub_row is not None
    rendered = await svc.diary.render(day)
    assert "## 每日总结" in rendered
    assert "红石自动分拣机的漏斗锁存思路" in rendered

    # 2. Real MinecraftPlugin connects on PluginBus, loads KV strategy, injects into mc.play.
    async with connect_mc_plugin_on_bus(bus, clock=lambda: NOW) as (plugin, _pipe):
        active = plugin.brain.active_macro_strategy()
        assert active is not None
        assert active["title"] == "河岸营地铁装筹备"
        assert active["materials"] == {"iron_ingot": 16, "torch": 24, "oak_log": 16}
        assert active["target_pos"] == {"x": 88, "y": 64, "z": -32, "dimension": "overworld"}
        assert len(json.dumps(active, ensure_ascii=False, separators=(",", ":"))) <= 450

        plugin.apply_snapshot(connected_snapshot())
        gen_payload = plugin.brain._build_generate_payload(
            trigger="cruise",
            snap=plugin.snapshot,
            chat_batch=[],
            event_batch=[],
        )
        assert gen_payload["macro_strategy"] == active

    # 3. Verify 0-LLM export reflects both applied items with exact documented schema keys.
    screen_before = len(gw.screen_calls)
    gen_before = len(gw.generate_calls)
    export = await bridge.build_export_payload(now=NOW)
    assert len(gw.screen_calls) == screen_before
    assert len(gw.generate_calls) == gen_before
    assert export["schema_version"] == 1
    assert export["day"] == day
    assert "public_digest" in export["patrol_diary"]
    assert any(
        r["day"] == day
        and r["status"] == "done"
        and r["is_public"] is True
        and "红石自动分拣机" in r.get("public_highlight", "")
        for r in export["patrol_diary"]["recent_summaries"]
    )
    assert export["minecraft"]["active_strategy_plan"] is not None
    assert "automation_strategy_v1" in export["minecraft"]["kv_metadata"]
    assert export["bilibili"]["drafts_quota"]["max_pending"] == MAX_PENDING_DRAFTS
    assert "watched_history" in export["bilibili"]
    assert "patrol_runs" in export["bilibili"]
    assert "active_public_events" in export["world_state"]
    assert "total_pending" in export["world_state"]["expiring_commitments_summary"]
    assert "last_24h_count" in export["ops_telemetry"]["decision_audit"]
    assert len(export["inbox_ack"]["recent_receipts"]) == 2


@pytest.mark.asyncio
async def test_e2e_local_api_ingest_and_receipts_query_match_local_client_contract(
    admin_api: Any,
) -> None:
    """Verify local-first HTTP endpoints, admin_query_forbidden, and pending-only Bili draft."""
    app, client, _gw = admin_api
    svc = app.state.service

    # URL query strings are strictly rejected by AdminAuth across all /admin/* endpoints.
    bad_q = await client.get("/admin/api/automation-bridge/receipts?limit=10")
    assert bad_q.status_code == 400
    assert bad_q.json()["detail"] == "admin_query_forbidden"

    # Enable bridge and diary delegation via runtime config endpoint.
    cfg_res = await client.post(
        "/admin/api/automation-bridge/config",
        json={
            "automation_bridge_enabled": True,
            "automation_diary_skip_paid_llm": True,
        },
    )
    assert cfg_res.status_code == 200
    assert cfg_res.json()["config"]["automation_bridge_enabled"] is True
    assert svc.s.automation_diary_skip_paid_llm is True

    # Ingest all 5 kinds (including >500 char bili_draft to verify NFKC trim + pending_approval).
    long_draft = "今天刷到超棒的开源硬件分享！" + "很值得记录一下制作细节。" * 50
    assert 500 < len(long_draft) <= 800
    ingest_res = await client.post(
        "/admin/api/automation-bridge/ingest",
        json={
            "schema_version": 1,
            "updated_at": "2026-12-22T22:30:00+08:00",
            "items": [
                {
                    "kind": "diary_summary",
                    "id": "local-diary-2026-12-22-v1",
                    "day": "2026-12-22",
                    "summary": "本地直连写入的公开巡逻手账。",
                    "highlights": ["本地零延迟投递"],
                },
                {
                    "kind": "mc_strategy",
                    "id": "local-mc-2026-12-23-v1",
                    "day": "2026-12-23",
                    "title": "农田与熔炉基地",
                    "objective": "搭建自动烤肉与小麦田",
                    "steps": ["用acquire备齐wheat_seeds与cobblestone"],
                    "materials": {"wheat_seeds": 16, "cobblestone": 32},
                    "ttl_hours": 24,
                },
                {
                    "kind": "bili_draft",
                    "id": "local-bili-draft-v1",
                    "text": long_draft,
                    "topic_hint": "开源硬件巡逻随笔",
                    "source_bvids": ["BV1xx411c7mD"],
                },
                {
                    "kind": "world_morning_seed",
                    "id": "local-seed-2026-12-23-v1",
                    "day": "2026-12-23",
                    "theme": "冬日农田慢生活",
                    "narrative_seed": "上午先去MC种麦子，下午逛B站听听音乐。",
                    "suggested_focus": ["mc_farm", "bili_music"],
                    "ttl_hours": 24,
                },
                {
                    "kind": "bili_study_note",
                    "id": "local-study-BV1xx411c7mD-v1",
                    "bvid": "BV1xx411c7mD",
                    "title": "ESP32低功耗睡眠模式详解",
                    "summary": "Deep-sleep电流可降至10uA，适合太阳能传感器节点。",
                    "tags": ["esp32", "hardware"],
                },
            ],
        },
    )
    assert ingest_res.status_code == 200
    body = ingest_res.json()
    assert body["source"] == "local_api"
    assert body["processed"] == 5
    assert body["applied"] == 5
    assert body["rejected"] == 0
    assert body["failed"] == 0

    # Verify bili_draft entered pending_approval (never published) and was trimmed <= 500 chars.
    drafts_listing = await svc.bili_drafts.list_drafts()
    assert drafts_listing["pending_count"] == 1
    assert len(drafts_listing["items"]) == 1
    draft = drafts_listing["items"][0]
    assert draft["status"] == "pending_approval"
    assert draft["published_at"] is None
    assert draft["dyn_id_str"] is None
    assert len(draft["text"]) <= MAX_DRAFT_TEXT_CHARS

    # Verify POST /receipts/query matches automation_local_client.py JSON body contract.
    q_res = await client.post(
        "/admin/api/automation-bridge/receipts/query",
        json={"limit": 10, "offset": 0, "kind": "mc_strategy", "status": "applied"},
    )
    assert q_res.status_code == 200
    q_data = q_res.json()
    assert q_data["total"] == 1
    assert q_data["items"][0]["item_id"] == "local-mc-2026-12-23-v1"

    # Verify GET /export reflects live applied state with 0 LLM calls.
    exp_res = await client.get("/admin/api/automation-bridge/export")
    assert exp_res.status_code == 200
    exp = exp_res.json()
    assert exp["bilibili"]["drafts_quota"]["pending"] == 1
    assert exp["bilibili"]["drafts_quota"]["created_today_automation"] == 1
    assert exp["minecraft"]["active_strategy_plan"] is not None
