"""Tests for daily-rolled-up MC session recaps, KV restart persistence, and milestone isolation."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hakimi.security import Rejected
from hakimi.social import owner_target
from plugins.minecraft.play_brain import DailyRecapState, McBrainConfig
from plugins.minecraft.play_brain_recap import (
    _format_daily_recap_summary,
    _format_public_daily_summary,
    _merge_daily_milestones,
    _merge_daily_recap_state,
    _resolve_daily_chats,
)
from tests.helpers.mc_play_brain import (
    allow_budget,
    connect_mc_plugin_on_bus,
    connected_snapshot,
    make_decision_json,
    make_mc_node_transport,
    make_unit_mc_plugin,
    wait_until,
)
from tests.helpers.mc_play_brain import brain_bus_env as brain_bus_env
from tests.test_plugin_bus import _PluginSocket
from tests.test_plugin_bus import plugin_env as plugin_env

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _ts_shanghai(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=_SHANGHAI_TZ).timestamp()


def test_merge_daily_milestones_prioritizes_high_signal_over_routine() -> None:
    """High-signal achievements stay ahead of routine survival notices under cap."""
    routine_batch = [
        "食物告急",
        "血量告急",
        "搭建避险掩体",
        "离开掩体",
        "外出探索",
        "长途赶路",
        "遇到苦力怕预警",
        "残血后撤回血",
    ]
    achievements = [
        "挖矿iron_ore",
        "熔炼iron_ingot",
        "晋升铁器阶段",
        "合成iron_pickaxe",
        "发现diamond_ore",
        "意外阵亡",
    ]
    merged = _merge_daily_milestones(
        routine_batch, [*achievements, "食物告急", "外出探索"], limit=10
    )
    assert len(merged) == 10
    # All 6 high-signal achievements appear first and are preserved verbatim.
    assert merged[:6] == achievements
    # Remaining 4 slots are filled with deduplicated routine items.
    assert len(set(merged)) == 10
    assert all(m in routine_batch for m in merged[6:])

    # Routine-only day still keeps its notices cleanly (never blank).
    quiet = _merge_daily_milestones([], ["食物告急", "外出探索", "食物告急"], limit=10)
    assert quiet == ["食物告急", "外出探索"]


def test_merge_daily_recap_state_idempotency_rollover_and_formatting() -> None:
    """Same-day sessions merge cumulatively; duplicate key is idempotent; new day resets."""
    empty = DailyRecapState()
    s1 = _merge_daily_recap_state(
        empty,
        local_date="2026-12-13",
        duration_minutes=90,
        stage="stone",
        players=["M1haiier"],
        chat_highlights=["M1haiier:走下矿->好哒"],
        milestones=["食物告急", "挖矿iron_ore"],
        business_key="mc-recap:1797119444",
    )
    assert s1.date == "2026-12-13"
    assert s1.session_count == 1
    assert s1.total_minutes == 90
    assert s1.highest_stage == "stone"
    txt1 = _format_daily_recap_summary(s1)
    assert txt1.startswith("2026-12-13 我在 MC 和M1haiier联机玩了90分钟(石器阶段)")
    assert "挖矿铁矿" in txt1
    assert "iron_ore" not in txt1

    # Re-applying the exact same business_key does not double-count minutes or sessions.
    s1_dup = _merge_daily_recap_state(
        s1,
        local_date="2026-12-13",
        duration_minutes=90,
        stage="stone",
        players=["M1haiier"],
        chat_highlights=["M1haiier:走下矿->好哒"],
        milestones=["食物告急", "挖矿iron_ore"],
        business_key="mc-recap:1797119444",
    )
    assert s1_dup.session_count == 1
    assert s1_dup.total_minutes == 90

    # Session 2 on same date upgrades stage to iron, adds player/chat/milestone, sums duration.
    s2 = _merge_daily_recap_state(
        s1,
        local_date="2026-12-13",
        duration_minutes=59,
        stage="iron",
        players=["Alice"],
        chat_highlights=["Alice:来熔铁->马上"],
        milestones=["熔炼iron_ingot", "晋升铁器阶段", "食物告急"],
        business_key="mc-recap:1797132644",
    )
    assert s2.session_count == 2
    assert s2.total_minutes == 149
    assert s2.highest_stage == "iron"
    assert s2.players == ["M1haiier", "Alice"]
    txt2 = _format_daily_recap_summary(s2)
    expected_prefix = "2026-12-13 我在 MC 和M1haiier、Alice联机玩了2次共149分钟(铁器阶段)"
    assert txt2.startswith(expected_prefix)
    assert "挖矿铁矿" in txt2
    assert "熔炼铁锭" in txt2
    assert "晋升铁器阶段" in txt2
    assert "iron_ore" not in txt2
    assert len(txt2) <= 360

    # Session 3 on same date drops briefly back to stone gear -> highest_stage stays iron!
    s3 = _merge_daily_recap_state(
        s2,
        local_date="2026-12-13",
        duration_minutes=30,
        stage="stone",
        players=[],
        chat_highlights=[],
        milestones=["意外阵亡"],
        business_key="mc-recap:1797150000",
    )
    assert s3.session_count == 3
    assert s3.total_minutes == 179
    assert s3.highest_stage == "iron"

    # Next calendar day rolls over cleanly.
    next_day = _merge_daily_recap_state(
        s3,
        local_date="2026-12-14",
        duration_minutes=45,
        stage="iron",
        players=[],
        chat_highlights=[],
        milestones=["发现diamond_ore"],
        business_key="mc-recap:1797200000",
    )
    assert next_day.date == "2026-12-14"
    assert next_day.session_count == 1
    assert next_day.total_minutes == 45
    assert next_day.players == []
    assert next_day.milestones == ["发现diamond_ore"]


@pytest.mark.asyncio
async def test_daily_rollup_survives_plugin_restart_via_kv_and_preserves_privacy() -> None:
    """KV progression persistence merges same-day sessions across restarts without leaking chat."""
    now_box = [_ts_shanghai(2026, 12, 13, 9, 0)]
    kv_store: dict[str, Any] = {}
    emitted: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def _pass_screen(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"passed": True}

    async def _record_emit(
        event_type: str, payload: dict[str, Any] | None = None, **kwargs: Any
    ) -> None:
        emitted.append((event_type, dict(payload or {}), dict(kwargs)))

    # Process #1: 90-min session with private chat & mining
    p1 = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        kv_store=kv_store,
        emit_world_event=_record_emit,
        budget=allow_budget,
        screen=_pass_screen,
        brain_config=McBrainConfig(pure_virtual_clock=True),
        mark_client_connected=True,
    )
    try:
        await p1.update_snapshot(
            connected_snapshot(
                nearby_players=["M1haiier"],
                equipment={"main_hand": "iron_pickaxe"},
                updated_at=now_box[0],
            )
        )
        p1.brain._record_turn_recap(
            chat_batch=[("M1haiier", "私密暗号CHAT_ALPHA")],
            clean_say="记好啦",
            action="mine",
            action_ok=True,
            outcome_note="mine:iron_orex6",
            last_res={"ok": True, "block": "iron_ore"},
        )
        now_box[0] += 90 * 60.0
        assert await p1.brain.flush_session_recap(reason="life_block_end") is True
        await p1.brain.save_progression_state()
    finally:
        await p1.close()

    assert "mc_progression_state" in kv_store
    saved_daily = kv_store["mc_progression_state"]["daily_recap"]
    assert saved_daily["date"] == "2026-12-13"
    assert saved_daily["session_count"] == 1
    assert saved_daily["total_minutes"] == 90

    # Process #2 (after container restart on same day): loads KV and plays 60-min solo session
    now_box[0] = _ts_shanghai(2026, 12, 13, 12, 30)
    p2 = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        kv_store=kv_store,
        emit_world_event=_record_emit,
        budget=allow_budget,
        screen=_pass_screen,
        brain_config=McBrainConfig(pure_virtual_clock=True),
        mark_client_connected=True,
    )
    try:
        await p2.brain.load_waypoints()
        assert p2.brain._progression.daily_recap.date == "2026-12-13"
        assert p2.brain._progression.daily_recap.total_minutes == 90
        # Public telemetry/context/sensors NEVER leak private chat from persisted daily_recap!
        assert "CHAT_ALPHA" not in json.dumps(p2.build_context_data(), ensure_ascii=False)
        assert "CHAT_ALPHA" not in json.dumps(p2.brain.telemetry(), ensure_ascii=False)
        assert "CHAT_ALPHA" not in p2.format_sensor_summary()

        await p2.update_snapshot(
            connected_snapshot(
                nearby_players=[],
                equipment={"main_hand": "iron_pickaxe"},
                updated_at=now_box[0],
            )
        )
        p2.brain._record_turn_recap(
            action="smelt",
            action_ok=True,
            outcome_note="smelted:iron_ingotx4",
            last_res={"ok": True, "output_item": "iron_ingot"},
        )
        now_box[0] += 60 * 60.0
        assert await p2.brain.flush_session_recap(reason="life_block_end") is True
    finally:
        await p2.close()

    recaps = [(pl, kw) for et, pl, kw in emitted if et == "mc_session_recap"]
    assert len(recaps) == 2
    pl1, kw1 = recaps[0]
    pl2, kw2 = recaps[1]

    # Per-session business_keys stay distinct so global_events / PatrolDiary record both sessions.
    assert kw1["business_key"] != kw2["business_key"]
    assert kw1["business_key"].startswith("mc-recap:")
    assert kw2["business_key"].startswith("mc-recap:")

    # Durable proposition topic & chronicle_dedupe_key stay stable per Shanghai calendar date!
    assert kw1["chronicle_topic"] and "M1haiier" in kw1["chronicle_topic"]
    assert kw2["chronicle_topic"] and "M1haiier" in kw2["chronicle_topic"]
    assert kw1["chronicle_dedupe_key"] == "mc-recap:2026-12-13"
    assert kw2["chronicle_dedupe_key"] == "mc-recap:2026-12-13"

    # Second emission carries the merged daily rollup across container restart!
    assert "2次共150分钟" in kw2["chronicle_text"]
    assert "挖矿铁矿" in kw2["chronicle_text"]
    assert "熔炼铁锭" in kw2["chronicle_text"]
    assert "iron_ore" not in kw2["chronicle_text"]
    assert "iron_ingot" not in kw2["chronicle_text"]
    assert "CHAT_ALPHA" in kw2["chronicle_text"]
    assert kw2["chronicle_tags"] == ["minecraft", "MC游玩", "M1haiier"]
    assert pl2["daily_session_count"] == 2
    assert pl2["daily_total_minutes"] == 150

    # Public patrol_summary NEVER leaks private player chat (and is omitted for routine chores).
    assert "CHAT_ALPHA" not in pl1.get("patrol_summary", "")
    assert "CHAT_ALPHA" not in pl2.get("patrol_summary", "")


@pytest.mark.asyncio
async def test_e2e_multi_session_daily_rollup_day_rollover_and_milestone_preserved(
    brain_bus_env: Any,
) -> None:
    """3 same-day sessions -> 1 semantic_fact (heat=3); next day -> 2nd fact; MC里程碑 preserved."""
    _, svc, bus, gw = brain_bus_env
    now_box = [_ts_shanghai(2026, 12, 13, 9, 0)]
    svc.node_transport = make_mc_node_transport(
        dispatch_goal=lambda _p: {"ok": True, "accepted": True, "bridge_ready": True}
    )
    gw.generate_reply = make_decision_json("idle", reason="ok")

    async with connect_mc_plugin_on_bus(
        bus,
        clock=lambda: now_box[0],
        brain_config=McBrainConfig(
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
            pure_virtual_clock=True,
        ),
    ) as (plugin, _pipe):
        owner_msg = owner_target(svc.s, "onebot", now_box[0], "mc-daily-e2e")
        assert owner_msg is not None

        def _owner_mc_entries() -> list[dict[str, Any]]:
            snap = svc.owner_memory._load_snapshot_sync()
            if snap is None:
                return []
            return [e for e in snap["entries"].values() if e["source"] == "minecraft"]

        # Day 1 Session 1 (09:00 -> 10:30): iron stage -> MC里程碑:铁器阶段 + Day 1 recap
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(
                    nearby_players=[],
                    equipment={"main_hand": "iron_pickaxe"},
                    updated_at=now_box[0],
                ),
            }
        )
        await wait_until(lambda: plugin.snapshot.connected is True)
        plugin.brain._record_turn_recap(
            action="mine",
            action_ok=True,
            outcome_note="mine:iron_orex5",
            last_res={"ok": True, "block": "iron_ore"},
        )
        now_box[0] += 90 * 60.0
        await plugin.dispatch_goal({"action_type": "disconnect"})
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": {"connected": False, "bridge_ready": True},
            }
        )
        await wait_until(
            lambda: (
                any("2026-12-13" in e["text"] for e in _owner_mc_entries())
                and any("铁器阶段" in e["topic"] for e in _owner_mc_entries())
            )
        )

        # Day 1 Session 2 (12:00 -> 13:00): merges into same daily fact (heat=2)
        now_box[0] = _ts_shanghai(2026, 12, 13, 12, 0)
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(
                    nearby_players=["M1haiier"],
                    equipment={"main_hand": "iron_pickaxe"},
                    updated_at=now_box[0],
                ),
            }
        )
        await wait_until(lambda: plugin.snapshot.connected is True)
        plugin.brain._record_turn_recap(
            action="craft",
            action_ok=True,
            outcome_note="crafted:shieldx1",
            last_res={"ok": True, "item_name": "shield"},
        )
        now_box[0] += 60 * 60.0
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": {"connected": False, "bridge_ready": True},
            }
        )
        await wait_until(
            lambda: any("2026-12-13" in e["text"] and e["heat"] == 2 for e in _owner_mc_entries())
        )

        # Day 1 Session 3 (18:00 -> 19:30): merges into same daily fact (heat=3)
        now_box[0] = _ts_shanghai(2026, 12, 13, 18, 0)
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(
                    nearby_players=[],
                    equipment={"main_hand": "iron_pickaxe"},
                    updated_at=now_box[0],
                ),
            }
        )
        await wait_until(lambda: plugin.snapshot.connected is True)
        plugin.brain._record_turn_recap(
            action="smelt",
            action_ok=True,
            outcome_note="smelted:cooked_beefx4",
            last_res={"ok": True, "output_item": "cooked_beef"},
        )
        now_box[0] += 90 * 60.0
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": {"connected": False, "bridge_ready": True},
            }
        )
        await wait_until(
            lambda: any("2026-12-13" in e["text"] and e["heat"] == 3 for e in _owner_mc_entries())
        )

        # Day 2 Session 1 (next day 09:00 -> 10:00): high-signal diamond find creates 2nd fact!
        now_box[0] = _ts_shanghai(2026, 12, 14, 9, 0)
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(
                    nearby_players=[],
                    equipment={"main_hand": "iron_pickaxe"},
                    updated_at=now_box[0],
                ),
            }
        )
        await wait_until(lambda: plugin.snapshot.connected is True)
        plugin.brain._record_turn_recap(
            action="mine",
            action_ok=True,
            outcome_note="mine:diamond_orex2",
            last_res={"ok": True, "block": "diamond_ore"},
        )
        now_box[0] += 60 * 60.0
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": {"connected": False, "bridge_ready": True},
            }
        )
        await wait_until(lambda: any("2026-12-14" in e["text"] for e in _owner_mc_entries()))

        # Verify final standalone OwnerMemory rows: exactly 1 milestone + 2 daily facts (NOT 5!).
        mc_entries = _owner_mc_entries()
        assert len(mc_entries) == 3
        milestone = next(e for e in mc_entries if "铁器阶段" in e["topic"] and "解锁" in e["topic"])
        assert milestone["topic"] == "MC解锁铁器阶段"
        day1 = next(e for e in mc_entries if "2026-12-13" in e["text"])
        assert day1["heat"] == 3
        assert "3次共240分钟" in day1["text"]
        assert "挖矿铁矿" in day1["text"]
        assert "合成盾牌" in day1["text"]
        assert "熔炼熟牛肉" in day1["text"]
        assert "iron_ore" not in day1["text"]
        assert {"minecraft", "MC游玩", "M1haiier"} <= set(day1["tags"])

        day2 = next(e for e in mc_entries if "2026-12-14" in e["text"])
        assert day2["heat"] == 1
        assert "60分钟" in day2["text"]
        assert "挖矿钻石矿" in day2["text"]
        assert "diamond_ore" not in day2["text"]

        # Verify P1 isolation: Zone 1 Owner DualMemory chronicle has ZERO autonomous MC pollution!
        dual_topics = {e["topic"] for e in (await svc.sessions.dual.view(owner_msg))["entries"]}
        assert dual_topics == set()

        # Verify global_events still kept all 4 individual per-session mc_session_recap pulses!
        async with svc.store.lock:
            recap_rows = await svc.store.all(
                "SELECT id FROM global_events "
                "WHERE source_module='minecraft' AND event_type='mc_session_recap'"
            )
        assert len(recap_rows) == 4


@pytest.mark.asyncio
async def test_plugin_bus_generic_chronicle_text_and_dedupe_key(plugin_env: Any) -> None:
    """Generic PluginBus world.event supports decoupled chronicle_text & chronicle_dedupe_key."""
    _app, svc, bus, _gw, _client = plugin_env
    await bus.create_plugin("game_watch", "游戏记录", ["sensors"])
    sock = _PluginSocket()
    runner = asyncio.create_task(
        bus.serve(
            sock.receive,
            sock.send,
            sock.close,
            source_ip="127.0.0.1",
            plugin_id="game_watch",
        )
    )
    try:
        await sock.push(
            {
                "type": "plugin.hello",
                "protocol_version": 1,
                "display_name": "游戏记录",
                "scopes": ["sensors"],
            }
        )
        await sock.recv_until(lambda m: m["type"] == "plugin.ready")

        for idx, (bkey, sess_sum, daily_txt) in enumerate(
            [
                ("sess-1", "第1局结束(30分)", "2026-12-13 日结：1次共30分，刷副本"),
                ("sess-2", "第2局结束(45分)", "2026-12-13 日结：2次共75分，刷副本、打Boss"),
            ],
            start=1,
        ):
            await sock.push(
                {
                    "type": "world.event",
                    "id": f"we-g-{idx}",
                    "event_type": "play_recap",
                    "importance": "normal",
                    "business_key": bkey,
                    "summary": sess_sum,
                    "owner_recap": True,
                    "chronicle_topic": "游戏日结:2026-12-13",
                    "chronicle_text": daily_txt,
                    "chronicle_dedupe_key": "game-day:2026-12-13",
                    "chronicle_tags": ["game_watch", "日结"],
                }
            )
            target_id = f"we-g-{idx}"
            ack = (await sock.recv_until(lambda m, tid=target_id: m.get("id") == tid))[-1]
            assert ack["accepted"] is True

        # Identity ring keeps both per-session summaries.
        recaps = svc.identity.owner_other_surface_recent("onebot")
        assert len(recaps) == 2
        assert "第1局结束" in recaps[0]["summary"]
        assert "第2局结束" in recaps[1]["summary"]

        # OwnerMemory collapses into 1 row with heat=2 and latest chronicle_text.
        snap = svc.owner_memory._load_snapshot_sync()
        assert snap is not None
        entries = [e for e in snap["entries"].values() if e["source"] == "game_watch"]
        assert len(entries) == 1
        assert entries[0]["topic"] == "游戏日结:2026-12-13"
        assert entries[0]["heat"] == 2
        assert "2次共75分" in entries[0]["text"]
        assert "打Boss" in entries[0]["text"]

        # Invalid non-string chronicle_dedupe_key fails schema validation cleanly.
        with pytest.raises(Rejected, match="plugin_invalid_schema"):
            await bus._handle_world_event(
                bus._sessions["game_watch"],
                {
                    "type": "world.event",
                    "event_type": "play_recap",
                    "payload": {},
                    "chronicle_dedupe_key": 12345,
                },
            )
    finally:
        await sock.close(1000)
        await asyncio.wait_for(runner, 2.0)


@pytest.mark.asyncio
async def test_progression_daily_recap_roundtrip_and_legacy_json_migration() -> None:
    """Explicit peer_chats/self_monologues round-trip cleanly; legacy JSON fails closed."""
    now_box = [_ts_shanghai(2026, 12, 20, 10, 0)]

    async def _pass_screen(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"passed": True}

    # 1. Solo monologue round-trip via KV persists explicit self_monologues and stays solo.
    solo_kv: dict[str, Any] = {}
    solo_emitted: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def _solo_emit(
        event_type: str, payload: dict[str, Any] | None = None, **kwargs: Any
    ) -> None:
        solo_emitted.append((event_type, dict(payload or {}), dict(kwargs)))

    p_solo1 = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        kv_store=solo_kv,
        emit_world_event=_solo_emit,
        budget=allow_budget,
        screen=_pass_screen,
        brain_config=McBrainConfig(pure_virtual_clock=True),
        mark_client_connected=True,
    )
    try:
        await p_solo1.update_snapshot(connected_snapshot(nearby_players=[], updated_at=now_box[0]))
        p_solo1.brain.record_direct_chat("今晚月光洒在麦田上超好看")
        now_box[0] += 180.0
        assert await p_solo1.brain.flush_session_recap(reason="disconnect") is True
        await p_solo1.brain.save_progression_state()
    finally:
        await p_solo1.close()

    saved_solo = solo_kv["mc_progression_state"]["daily_recap"]
    assert saved_solo["players"] == []
    assert saved_solo["peer_chats"] == []
    assert saved_solo["chat_highlights"] == []
    assert saved_solo["self_monologues"] == ["今晚月光洒在麦田上超好看"]

    p_solo2 = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        kv_store=solo_kv,
        emit_world_event=_solo_emit,
        budget=allow_budget,
        screen=_pass_screen,
        brain_config=McBrainConfig(pure_virtual_clock=True),
        mark_client_connected=True,
    )
    try:
        await p_solo2.brain.load_waypoints()
        reloaded_solo = p_solo2.brain._progression.daily_recap
        assert reloaded_solo.peer_chats == []
        assert reloaded_solo.self_monologues == ["今晚月光洒在麦田上超好看"]
        pub_solo = _format_public_daily_summary(reloaded_solo)
        assert pub_solo is not None and "麦田" in pub_solo
    finally:
        await p_solo2.close()

    # 2. Co-op session with spoofed nickname "Bot" round-trips and blocks later solo public leak.
    coop_kv: dict[str, Any] = {}
    coop_emitted: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def _coop_emit(
        event_type: str, payload: dict[str, Any] | None = None, **kwargs: Any
    ) -> None:
        coop_emitted.append((event_type, dict(payload or {}), dict(kwargs)))

    now_box[0] = _ts_shanghai(2026, 12, 20, 11, 0)
    p_coop1 = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        kv_store=coop_kv,
        emit_world_event=_coop_emit,
        budget=allow_budget,
        screen=_pass_screen,
        brain_config=McBrainConfig(pure_virtual_clock=True),
        mark_client_connected=True,
    )
    try:
        await p_coop1.update_snapshot(connected_snapshot(nearby_players=[], updated_at=now_box[0]))
        p_coop1.brain._record_turn_recap(
            chat_batch=[("Bot", "私密暗号SECRET_BOT_1")],
            clean_say="好哒",
        )
        now_box[0] += 180.0
        assert await p_coop1.brain.flush_session_recap(reason="disconnect") is True
        await p_coop1.brain.save_progression_state()
    finally:
        await p_coop1.close()

    saved_coop = coop_kv["mc_progression_state"]["daily_recap"]
    assert saved_coop["players"] == ["Bot"]
    assert saved_coop["peer_chats"] == ["Bot:私密暗号SECRET_BOT_1->好哒"]
    assert saved_coop["self_monologues"] == []

    now_box[0] = _ts_shanghai(2026, 12, 20, 14, 0)
    p_coop2 = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        kv_store=coop_kv,
        emit_world_event=_coop_emit,
        budget=allow_budget,
        screen=_pass_screen,
        brain_config=McBrainConfig(pure_virtual_clock=True),
        mark_client_connected=True,
    )
    try:
        await p_coop2.brain.load_waypoints()
        await p_coop2.update_snapshot(connected_snapshot(nearby_players=[], updated_at=now_box[0]))
        p_coop2.brain.record_direct_chat("下午独自看夕阳真美")
        now_box[0] += 180.0
        assert await p_coop2.brain.flush_session_recap(reason="disconnect") is True
    finally:
        await p_coop2.close()

    recap2_pl, recap2_kw = [(pl, kw) for et, pl, kw in coop_emitted if et == "mc_session_recap"][-1]
    assert recap2_kw["participants"] == ["Bot"]
    assert recap2_kw["chat_highlights"] == ["Bot:私密暗号SECRET_BOT_1->好哒"]
    assert recap2_kw["public_summary"] is None
    assert "patrol_summary" not in recap2_pl

    # 3. Legacy persisted JSON with only untagged `chat_highlights` NEVER infers self monologues.
    legacy_kv: dict[str, Any] = {
        "mc_progression_state": {
            "progression_stage": "iron",
            "highest_stage": "iron",
            "daily_recap": {
                "date": "2026-12-20",
                "session_count": 1,
                "total_minutes": 25,
                "highest_stage": "iron",
                "players": [],
                "chat_highlights": [
                    "Bot:私密暗号ALPHA",
                    "Hakimi:私密暗号BETA",
                    "我:发现diamond_ore暗号",
                    "哈基米:私密暗号GAMMA",
                ],
                "milestones": [],
                "last_business_key": "mc-recap:1797724800",
            },
        }
    }
    legacy_emitted: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def _legacy_emit(
        event_type: str, payload: dict[str, Any] | None = None, **kwargs: Any
    ) -> None:
        legacy_emitted.append((event_type, dict(payload or {}), dict(kwargs)))

    now_box[0] = _ts_shanghai(2026, 12, 20, 16, 0)
    p_legacy = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        kv_store=legacy_kv,
        emit_world_event=_legacy_emit,
        budget=allow_budget,
        screen=_pass_screen,
        brain_config=McBrainConfig(pure_virtual_clock=True),
        mark_client_connected=True,
    )
    try:
        await p_legacy.brain.load_waypoints()
        loaded = p_legacy.brain._progression.daily_recap
        peers, monos = _resolve_daily_chats(loaded)
        assert peers == [
            "Bot:私密暗号ALPHA",
            "Hakimi:私密暗号BETA",
            "我:发现diamond_ore暗号",
            "哈基米:私密暗号GAMMA",
        ]
        assert monos == []
        assert _format_public_daily_summary(loaded) is None

        # Follow-up same-day solo monologue still cannot leak or publish while legacy peers exist.
        await p_legacy.update_snapshot(connected_snapshot(nearby_players=[], updated_at=now_box[0]))
        p_legacy.brain.record_direct_chat("晚上继续整理营地")
        now_box[0] += 180.0
        assert await p_legacy.brain.flush_session_recap(reason="disconnect") is True
    finally:
        await p_legacy.close()

    leg_pl, leg_kw = [(pl, kw) for et, pl, kw in legacy_emitted if et == "mc_session_recap"][-1]
    assert leg_kw["public_summary"] is None
    assert "patrol_summary" not in leg_pl
    assert any("Bot:私密暗号ALPHA" in c for c in leg_kw["chat_highlights"])
    assert any("Hakimi:私密暗号BETA" in c for c in leg_kw["chat_highlights"])
    assert any("我:发现钻石矿暗号" in c for c in leg_kw["chat_highlights"])
    assert any("哈基米:私密暗号GAMMA" in c for c in leg_kw["chat_highlights"])
    assert all("晚上继续整理营地" not in c for c in leg_kw["chat_highlights"])

    # Direct DailyRecapState with legacy untagged chat_highlights also fails closed.
    direct_legacy = DailyRecapState(
        date="2026-12-20",
        session_count=1,
        total_minutes=10,
        highest_stage="stone",
        players=[],
        chat_highlights=["Bot:机密消息", "我:发现diamond_ore"],
        milestones=[],
    )
    assert _resolve_daily_chats(direct_legacy) == (["Bot:机密消息", "我:发现diamond_ore"], [])
    assert _format_public_daily_summary(direct_legacy) is None
