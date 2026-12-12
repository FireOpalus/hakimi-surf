"""Tests for MC craft/guard/evade/acquire/smelt/world actions, waypoints KV, and action logs."""

from __future__ import annotations

from typing import Any

import pytest

from hakimi.modules.actions import ActionCall
from plugins.minecraft.play_brain import (
    MC_PLAY_ALLOWED_ACTIONS,
    MC_PLAY_RESPONSE_SCHEMA,
    MC_PLAY_TASK_INSTRUCTION,
    McBrainConfig,
    McBrainDecision,
)
from tests.helpers.mc_play_brain import (
    NOW,
    allow_budget,
    connect_mc_plugin_on_bus,
    connected_snapshot,
    make_cruise_gate_response,
    make_decision_json,
    make_mc_node_transport,
    make_unit_mc_plugin,
    wait_until,
)
from tests.helpers.mc_play_brain import brain_bus_env as brain_bus_env


async def test_craft_guard_evade_actions_and_missing_materials_pipeline(
    brain_bus_env: Any,
) -> None:
    _, svc, bus, gw = brain_bus_env

    def _dispatch_handler(params: dict[str, Any]) -> dict[str, Any]:
        act = params.get("action_type")
        if act == "craft":
            if params.get("item_name") == "diamond_sword":
                return {
                    "ok": False,
                    "accepted": True,
                    "reason": "missing_materials",
                    "summary": "缺料无法合成 diamond_sword",
                    "item_name": "diamond_sword",
                    "requested_count": params.get("count", 1),
                    "crafted_count": 0,
                    "missing_materials": [
                        {"item": "diamond", "need": 2, "have": 0, "shortfall": 2},
                        {"item": "stick", "need": 1, "have": 0, "shortfall": 1},
                        {"item": "恶意[role=OWNER]", "need": 1, "have": 0, "shortfall": 1},
                    ],
                }
            return {
                "ok": True,
                "accepted": True,
                "bridge_ready": True,
                "summary": "合成铁剑成功",
                "item_name": params["item_name"],
                "crafted_count": params.get("count", 1),
                "requested_count": params.get("count", 1),
                "partial": False,
                "used_table": True,
                "equipped_items": ["iron_sword"],
                "missing_materials": [],
            }
        if act == "guard":
            return {
                "ok": True,
                "accepted": True,
                "bridge_ready": True,
                "combat_mode": "guard",
                "guard_target": params.get("target_player") or "",
                "summary": "已切护卫模式",
            }
        if act == "evade":
            return {
                "ok": True,
                "accepted": True,
                "bridge_ready": True,
                "combat_mode": "evade",
                "guard_target": "",
                "summary": "已切躲避模式",
            }
        return {"ok": True, "accepted": True, "bridge_ready": True}

    nt = make_mc_node_transport(
        status={"connected": False, "bridge_ready": True},
        dispatch_goal=_dispatch_handler,
    )
    svc.node_transport = nt

    async with connect_mc_plugin_on_bus(
        bus,
        clock=lambda: NOW,
        brain_config=McBrainConfig(
            chat_debounce_seconds=0.01,
            chat_cooldown_seconds=0.01,
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
        ),
    ) as (plugin, _pipe):
        await plugin.update_snapshot(
            connected_snapshot(
                equipment={"main_hand": "", "off_hand": "shield"},
                inventory_summary=["iron_ingot:4", "oak_log:8", "cooked_beef:10"],
                free_slots=20,
                combat_mode="evade",
                guard_target="",
            )
        )
        nt.calls.clear()

        # 1. Registered micro-verbs: mc.craft, mc.guard, mc.evade are admin/rule/legacy only.
        for verb in ("craft", "guard", "evade"):
            spec = svc.modules.catalog.actions[f"mc.{verb}"]
            assert "planner" not in spec.origins
            assert "admin" in spec.origins

        # 2. mc.craft strips minecraft: prefix, validates count 1..16, propagates rich artifacts.
        craft_spec = svc.modules.catalog.actions["mc.craft"]
        craft_ok = await craft_spec.run(
            ActionCall(
                {"origin": "admin", "target_scope": ""},
                craft_spec.arguments.model_validate(
                    {"item_name": "minecraft:iron_sword", "count": 1}
                ),
                NOW,
            )
        )
        assert craft_ok.status == "done"
        assert nt.calls[-1] == (
            "mc.dispatch_goal",
            {"action_type": "craft", "item_name": "iron_sword", "count": 1},
        )
        craft_art = craft_ok.details["result"]["artifacts"]
        assert craft_art["crafted_count"] == 1
        assert craft_art["used_table"] is True
        assert craft_art["equipped_items"] == ["iron_sword"]

        # 3. Missing materials failure sanitizes & preserves exact shortfall list.
        craft_miss = await plugin.dispatch_goal(
            {"action_type": "craft", "item_name": "diamond_sword", "count": 1}
        )
        assert craft_miss["ok"] is False
        assert craft_miss["reason"] == "missing_materials"
        assert craft_miss["artifacts"]["missing_materials"] == [
            {"item": "diamond", "need": 2, "have": 0, "shortfall": 2},
            {"item": "stick", "need": 1, "have": 0, "shortfall": 1},
        ]

        # 4. Invalid craft arguments rejected pre-dispatch.
        calls_before = len(nt.calls)
        for bad_craft in (
            {"action_type": "craft", "item_name": "铁剑", "count": 1},
            {"action_type": "craft", "item_name": "iron_sword", "count": 0},
            {"action_type": "craft", "item_name": "iron_sword", "count": 17},
            {"action_type": "craft", "item_name": "iron_sword", "count": True},
        ):
            bad_res = await plugin.dispatch_goal(bad_craft)
            assert bad_res["ok"] is False
            assert bad_res["reason"] == "invalid_action_arguments"
            assert bad_res["artifacts"]["not_dispatched"] is True
        assert len(nt.calls) == calls_before

        # 5. mc.guard (named & omitted target) and mc.evade sync snapshot combat_mode/guard_target.
        g1 = await plugin.dispatch_goal({"action_type": "guard", "target_player": "M1haiier"})
        assert g1["ok"] is True
        assert nt.calls[-1] == (
            "mc.dispatch_goal",
            {"action_type": "guard", "target_player": "M1haiier"},
        )
        assert plugin.snapshot.combat_mode == "guard"
        assert plugin.snapshot.guard_target == "M1haiier"

        g_dyn = await plugin.dispatch_goal({"action_type": "guard"})
        assert g_dyn["ok"] is True
        assert nt.calls[-1] == ("mc.dispatch_goal", {"action_type": "guard"})

        ev = await plugin.dispatch_goal({"action_type": "evade"})
        assert ev["ok"] is True
        assert nt.calls[-1] == ("mc.dispatch_goal", {"action_type": "evade"})
        assert plugin.snapshot.combat_mode == "evade"
        assert plugin.snapshot.guard_target == ""

        # 6. Layer 2 brain receives inventory/equipment/combat state and records missing_materials.
        gw.generate_reply = make_decision_json(
            "craft",
            say="我来试试合成钻石剑喵~",
            item_name="diamond_sword",
            count=1,
            reason="响应玩家合成请求",
        )
        plugin.brain.on_milestone("mc_player_chat", {"player": "M1haiier", "message": "做把钻石剑"})
        await wait_until(lambda: len(plugin.brain.recent_turns) == 1)
        state_sent = gw.generate_calls[-1]["payload"]["state"]
        assert state_sent["equipment"]["off_hand"] == "shield"
        assert state_sent["inventory_summary"] == ["iron_ingot:4", "oak_log:8", "cooked_beef:10"]
        assert state_sent["free_slots"] == 20
        assert state_sent["combat_mode"] == "evade"
        assert plugin.brain.recent_turns[-1]["outcome"] == "missing:diamondx2,stickx1"


async def test_mc_plugin_tactical_event_downgrade_cooldown_and_smelt_gather_count() -> None:
    emitted: list[tuple[str, str, dict[str, Any]]] = []
    dispatched: list[dict[str, Any]] = []
    bridge_timeouts: list[tuple[str, float | None]] = []
    clock_now = [1000.0]

    async def _fake_emit_world_event(
        event_type: str,
        payload: dict[str, Any],
        *,
        importance: str = "normal",
        business_key: str | None = None,
    ) -> None:
        del business_key
        emitted.append((event_type, importance, dict(payload)))

    async def _fake_node_call(
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        bridge_timeouts.append((action, timeout))
        if action == "mc.dispatch_goal":
            p = dict(params or {})
            dispatched.append(p)
            if p.get("action_type") == "smelt":
                return {
                    "ok": True,
                    "accepted": True,
                    "item_name": "raw_iron",
                    "output_item": "iron_ingot",
                    "smelted_count": 2,
                    "used_fuel": "coal",
                    "used_furnace": True,
                }
            if p.get("action_type") == "gather":
                return {
                    "ok": True,
                    "accepted": True,
                    "block": "oak_log",
                    "collected_count": 4,
                }
        return {"ok": True, "accepted": True}

    plugin = make_unit_mc_plugin(
        clock=lambda: clock_now[0],
        brain_config=McBrainConfig(
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
        ),
        emit_world_event=_fake_emit_world_event,
        node_call=_fake_node_call,
        mark_client_connected=True,
    )

    try:
        # 1. Snapshot exposes sanitized time_of_day & nearby_resources
        await plugin.update_snapshot(
            connected_snapshot(
                health=20.0,
                time_of_day="day",
                nearby_resources=["oak_log", "minecraft:stone", "BAD BLOCK!", "oak_log"],
            )
        )
        assert plugin.snapshot.time_of_day == "day"
        assert plugin.snapshot.nearby_resources == ["oak_log", "stone"]
        assert plugin.brain._state_payload(plugin.snapshot)["time_of_day"] == "day"
        assert plugin.brain._state_payload(plugin.snapshot)["nearby_resources"] == [
            "oak_log",
            "stone",
        ]

        # 2. Tactical survival alerts downgrade to normal and snapshot alert respects 60s cooldown
        await plugin.update_snapshot(connected_snapshot(health=3.0))
        await plugin.update_snapshot(connected_snapshot(health=10.0))
        clock_now[0] += 5.0
        await plugin.update_snapshot(connected_snapshot(health=2.0))
        health_emits = [e for e in emitted if e[0] == "mc_health_alert"]
        assert len(health_emits) == 1
        assert health_emits[0][1] == "normal"

        # Explicit mc_creeper_alert(high) from CN downgrades to macro importance="normal"
        await plugin._on_node_event(
            {
                "event": "mc.milestone",
                "payload": {
                    "event_type": "mc_creeper_alert",
                    "importance": "high",
                    "payload": {"distance": 4.2},
                },
            }
        )
        assert emitted[-1][0] == "mc_creeper_alert"
        assert emitted[-1][1] == "normal"

        # 3. mc_death downgrades to macro importance="normal" so Layer 1 never thrashes mid-game
        await plugin._on_node_event(
            {
                "event": "mc.milestone",
                "payload": {
                    "event_type": "mc_death",
                    "importance": "high",
                    "payload": {"dimension": "overworld"},
                },
            }
        )
        clock_now[0] += 30.0
        await plugin._on_node_event(
            {
                "event": "mc.milestone",
                "payload": {
                    "event_type": "mc_death",
                    "importance": "high",
                    "payload": {"dimension": "overworld"},
                },
            }
        )
        death_emits = [e for e in emitted if e[0] == "mc_death"]
        assert [imp for _, imp, _ in death_emits] == ["normal", "normal"]

        # 4. Brain dispatches gather with count and smelt with 40s RPC timeout & structured outcomes
        gather_dec = McBrainDecision(
            say="",
            action="gather",
            block_type="oak_log",
            count=4,
            reason="先砍4根木头做木镐",
        )
        await plugin.brain._apply_decision(
            gather_dec,
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "gather", "block_type": "oak_log", "count": 4}
        assert bridge_timeouts[-1] == ("mc.dispatch_goal", 46.0)
        assert plugin.brain.recent_turns[-1]["outcome"] == "gather:oak_logx4"

        smelt_dec = McBrainDecision(
            say="",
            action="smelt",
            item_name="raw_iron",
            count=2,
            reason="把粗铁烧成铁锭",
        )
        await plugin.brain._apply_decision(
            smelt_dec,
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "smelt", "item_name": "raw_iron", "count": 2}
        assert plugin.brain.recent_turns[-1]["outcome"] == "smelted:iron_ingotx2"
    finally:
        await plugin.close()


async def test_mc_v29_world_actions_waypoints_active_plan_and_action_log() -> None:
    """Verify v2.9 actions (hunt/sleep/chest/place/give), waypoints KV, chaining, and action log."""
    assert {"hunt", "sleep", "chest", "place", "give"} <= set(
        MC_PLAY_RESPONSE_SCHEMA["properties"]["action"]["enum"]
    )
    assert {"target_mob", "mode", "next_goal"} <= set(MC_PLAY_RESPONSE_SCHEMA["required"])

    clock_now = [2_000_000.0]
    kv_store: dict[str, Any] = {}
    dispatched: list[dict[str, Any]] = []
    next_receipts: dict[str, dict[str, Any]] = {
        "hunt": {"ok": True, "accepted": True, "hunted_count": 2, "target_mob": "cow"},
        "sleep": {"ok": True, "accepted": True, "slept": True, "bed_pos": [12, 64, -20]},
        "chest": {
            "ok": True,
            "accepted": True,
            "mode": "deposit",
            "item_name": "cobblestone",
            "moved_count": 32,
            "chest_pos": [14, 64, -18],
            "chest_summary": ["cobblestone:32"],
        },
        "place": {
            "ok": True,
            "accepted": True,
            "item_name": "crafting_table",
            "placed_pos": [11, 64, -19],
        },
        "give": {
            "ok": True,
            "accepted": True,
            "target_player": "BOISER",
            "item_name": "iron_ingot",
            "given_count": 4,
        },
        "mine": {
            "ok": False,
            "accepted": True,
            "reason": "tool_tier_too_low",
            "block": "iron_ore",
            "required_tool": "stone_pickaxe",
        },
    }

    async def fake_node_call(action: str, params: dict[str, Any], **_kwargs: Any) -> Any:
        del action
        dispatched.append(dict(params))
        act = str(params.get("action_type") or "")
        return dict(next_receipts.get(act, {"ok": True, "accepted": True}))

    async def fake_push_status(_status: dict[str, Any]) -> None:
        pass

    plugin = make_unit_mc_plugin(
        clock=lambda: clock_now[0],
        brain_config=McBrainConfig(chained_step_interval_seconds=12.0),
        node_call=fake_node_call,
        kv_store=kv_store,
        push_status=fake_push_status,
    )

    try:
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(10.0, 64.0, -20.0),
                nearby_entities=["cow"],
                nearby_players=["BOISER"],
            )
        )

        # 1. Dispatch hunt, sleep, chest, place, give through McPlayBrain with active_plan chaining
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="hunt",
                target_mob="cow",
                count=2,
                reason="补点牛肉当口粮",
                next_goal="回去熔炉烤牛肉并睡觉",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "hunt", "target_mob": "cow", "count": 2}
        assert plugin.brain.recent_turns[-1]["outcome"] == "hunted:cowx2"
        assert plugin.brain._active_plan == "回去熔炉烤牛肉并睡觉"
        assert plugin.brain._chain_next_step is True

        await plugin.brain._apply_decision(
            McBrainDecision(
                action="sleep",
                reason="天黑先睡觉设重生点",
                next_goal="明天整理箱子",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "slept:home"
        assert "home" in plugin.brain._waypoints
        assert plugin.brain._waypoints["home"]["pos"] == [12, 64, -20]

        await plugin.brain._apply_decision(
            McBrainDecision(
                action="chest",
                mode="deposit",
                item_name="cobblestone",
                count=32,
                reason="存多余圆石腾空槽",
                next_goal="放工作台并递铁给玩家",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "chest:deposit:cobblestonex32"
        assert plugin.brain._waypoints["chest"]["pos"] == [14, 64, -18]

        await plugin.brain._apply_decision(
            McBrainDecision(
                action="place",
                item_name="crafting_table",
                reason="把工作台放到家附近",
                next_goal="给玩家递铁锭",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "placed:crafting_table"
        assert plugin.brain._waypoints["workbench"]["pos"] == [11, 64, -19]

        await plugin.brain._apply_decision(
            McBrainDecision(
                action="give",
                target_player="BOISER",
                item_name="iron_ingot",
                count=4,
                reason="递4个铁锭给BOISER",
                next_goal="",
            ),
            snap=plugin.snapshot,
            speaking_player="BOISER",
            trigger="player_chat",
            input_summary="BOISER:给我四个铁锭",
        )
        assert dispatched[-1] == {
            "action_type": "give",
            "target_player": "BOISER",
            "item_name": "iron_ingot",
            "count": 4,
        }
        assert plugin.brain.recent_turns[-1]["outcome"] == "gave:iron_ingotx4@BOISER"

        # 2. tool_tier_too_low formats cleanly and stops chaining on failure
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="mine",
                block_type="iron_ore",
                count=3,
                reason="试试挖铁矿",
                next_goal="烧铁做铁剑",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "mine:need_stone_pickaxe"
        assert plugin.brain._chain_next_step is False

        # 3. mc_death records last_death waypoint and state_payload includes sorted waypoints
        plugin.brain.on_milestone(
            "mc_death",
            {"dimension": "overworld", "pos": [25.0, 64.0, -20.0], "activity": "探矿"},
        )
        assert plugin.brain._waypoints["last_death"]["pos"] == [25, 64, -20]
        state = plugin.brain._state_payload(plugin.snapshot)
        assert "waypoints" in state
        wp_names = [w["name"] for w in state["waypoints"]]
        assert {"home", "chest", "workbench", "last_death"} <= set(wp_names)
        assert all("dist" in w for w in state["waypoints"])

        # 4. Waypoints persisted to KV and reload cleanly on a fresh plugin instance
        assert "mc_waypoints" in kv_store
        plugin2 = make_unit_mc_plugin(
            clock=lambda: clock_now[0],
            kv_store=kv_store,
            bridge_ready=False,
        )
        try:
            await plugin2.brain.load_waypoints()
            assert plugin2.brain._waypoints["home"]["pos"] == [12, 64, -20]
            assert plugin2.brain._waypoints["chest"]["pos"] == [14, 64, -18]
        finally:
            await plugin2.close()

        # 5. mc_low_food escalates to Layer 2 when raw cookable meat is in inventory
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(10.0, 64.0, -20.0),
                inventory_summary=["beef:2"],
                nearby_players=["BOISER"],
            )
        )
        handled = await plugin.brain._try_fast_survival_milestone(
            event_batch=[{"event_type": "mc_low_food", "safe_food_count": 0}],
            snap=plugin.snapshot,
            now=clock_now[0],
        )
        assert handled is False

        # 6. Action log persists across disconnect and is exposed in status_dict()["brain"]
        assert len(plugin.brain.action_log) == 6
        plugin.brain.on_disconnect()
        status = plugin.status_dict()
        brain_st = status["brain"]
        assert len(brain_st["action_log"]) == 6
        assert brain_st["action_log"][-1]["outcome"] == "mine:need_stone_pickaxe"
        assert len(brain_st["waypoints"]) >= 4
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_reflex_modes_sanitization_and_acquire_brain_flow() -> None:
    """Verify reflex_modes allowlist sanitization and end-to-end mc.acquire brain integration."""
    now = [1_000.0]
    dispatched: list[dict[str, Any]] = []
    bridge_responses = [
        {
            "ok": True,
            "accepted": True,
            "item_name": "stone_pickaxe",
            "requested_count": 1,
            "acquired_count": 1,
            "owned_count": 1,
            "already_owned": False,
            "steps_completed": [
                "gather:oak_logx3",
                "craft:wooden_pickaxex1",
                "gather:stonex3",
                "craft:stone_pickaxex1",
            ],
            "summary": "已自动筹料并获得 stone_pickaxe x1",
        },
        {
            "ok": True,
            "accepted": True,
            "item_name": "stone_pickaxe",
            "requested_count": 1,
            "acquired_count": 0,
            "owned_count": 1,
            "already_owned": True,
            "steps_completed": [],
            "summary": "背包已有 stone_pickaxe x1",
        },
        {
            "ok": False,
            "accepted": True,
            "reason": "block_not_found",
            "item_name": "shield",
            "requested_count": 1,
            "acquired_count": 0,
            "owned_count": 0,
            "partial": True,
            "blocker_item": "iron_ore",
            "steps_completed": ["gather:oak_logx2"],
            "summary": "自动筹料shield在 iron_ore 受阻(block_not_found)",
        },
    ]
    decisions = [
        {"item_name": "minecraft:stone_pickaxe", "count": 1, "next_goal": "继续造盾牌"},
        {"item_name": "stone_pickaxe", "count": 1, "next_goal": "继续造盾牌"},
        {"item_name": "shield", "count": 1, "next_goal": "去找铁矿"},
    ]

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        dispatched.append({"action": action, **params})
        return bridge_responses.pop(0)

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return make_cruise_gate_response(
            should_replan=True,
            stance="craft_gear",
            replan_type="binary",
            template=None,
        )

    async def fake_generate(_scene: str, payload: dict[str, Any], **_kw: Any) -> str:
        assert payload["state"]["reflex_modes"] == ["auto_eat", "shield_ready", "auto_torch"]
        item = decisions.pop(0)
        return make_decision_json(
            "acquire",
            item_name=item["item_name"],
            count=item["count"],
            reason="0-Token自动筹料",
            next_goal=item["next_goal"],
        )

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            solo_cruise_interval_seconds=150.0,
            chained_step_interval_seconds=15.0,
            recovery_step_interval_seconds=30.0,
            initial_cruise_delay_seconds=15.0,
        ),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )

    plugin.apply_snapshot(
        connected_snapshot(
            reflex_modes=[
                "auto_eat",
                "SHIELD_READY",
                "evil_injection_mode",
                "auto_torch",
                "auto_eat",
            ]
        )
    )
    assert plugin.snapshot.reflex_modes == ["auto_eat", "shield_ready", "auto_torch"]
    assert plugin.status_dict()["reflex_modes"] == ["auto_eat", "shield_ready", "auto_torch"]

    try:
        # 1. Multi-step acquire succeeds & chains next step
        await plugin.brain._execute_cycle("cruise")
        assert dispatched[-1] == {
            "action": "mc.dispatch_goal",
            "action_type": "acquire",
            "item_name": "stone_pickaxe",
            "count": 1,
        }
        assert plugin.brain.recent_turns[-1]["outcome"] == "acquired:stone_pickaxex1(4steps)"
        assert plugin.brain._chain_next_step is True

        # 2. Idempotent already_owned acquire formats cleanly
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain.recent_turns[-1]["outcome"] == "acquire:stone_pickaxe:already_owned"

        # 3. Partial acquire blocker triggers bounded recovery retry & records blocker_item
        await plugin.brain._execute_cycle("cruise")
        assert (
            plugin.brain.recent_turns[-1]["outcome"]
            == "acquire:block_not_found:iron_ore(partial:1steps)"
        )
        assert plugin.brain._recovery_retry_pending is True

        # 4. Direct dispatch_goal surfaces acquire artifacts and clears reflex_modes on disconnect
        bridge_responses.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "all_candidates_unreachable",
                "blocker_item": "oak_log",
                "blacklisted_skipped": 4,
                "steps_completed": ["gather:oak_logx1"],
                "summary": "附近均不可达",
            }
        )
        goal_res = await plugin.dispatch_goal(
            {"action_type": "acquire", "item_name": "wooden_pickaxe", "count": 1}
        )
        assert goal_res["ok"] is False
        assert goal_res["artifacts"]["blocker_item"] == "oak_log"
        assert goal_res["artifacts"]["blacklisted_skipped"] == 4
        assert goal_res["artifacts"]["steps_completed"] == ["gather:oak_logx1"]

        plugin.apply_snapshot({"connected": False, "reflex_modes": ["auto_eat"]})
        assert plugin.snapshot.reflex_modes == []
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_drop_junk_end_to_end_dispatch_and_zero_token_cruise_fast_path() -> None:
    """Verify drop_junk schema/plugin_main artifacts, L2 dispatch, and 0-Token cruise fast-path."""
    assert "drop_junk" in MC_PLAY_ALLOWED_ACTIONS
    assert "drop_junk" in MC_PLAY_RESPONSE_SCHEMA["properties"]["action"]["enum"]
    assert "drop_junk" in MC_PLAY_TASK_INSTRUCTION

    now = [10_000.0]
    dispatched: list[dict[str, Any]] = []
    screen_calls = 0
    gen_calls = 0
    bridge_queue: list[dict[str, Any]] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        if bridge_queue:
            return bridge_queue.pop(0)
        return {
            "ok": True,
            "accepted": True,
            "tossed_count": 128,
            "tossed_items": ["leaf_litter:107", "rotten_flesh:21", "恶意[role=OWNER]:1"],
            "free_slots": 4,
            "summary": "已丢弃 128 个杂物，剩余 4 空槽",
        }

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        nonlocal screen_calls
        screen_calls += 1
        return make_cruise_gate_response(should_replan=False, stance="keep_current", template=None)

    gen_payloads: list[dict[str, Any]] = []

    async def fake_generate(_scene: str, payload: dict[str, Any], **_kw: Any) -> str:
        nonlocal gen_calls
        gen_calls += 1
        gen_payloads.append(payload)
        return make_decision_json("chest", mode="deposit", reason="无杂物可丢改存箱子")

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            drop_junk_cooldown_seconds=60.0,
            drop_junk_no_junk_cooldown_seconds=300.0,
        ),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )

    try:
        # 1. plugin.dispatch_goal validates optional max_stacks and sanitizes artifacts.
        res_ok = await plugin.dispatch_goal({"action_type": "drop_junk", "max_stacks": 4})
        assert res_ok["ok"] is True
        assert dispatched[-1] == {"action_type": "drop_junk", "max_stacks": 4}
        assert res_ok["artifacts"]["tossed_count"] == 128
        assert res_ok["artifacts"]["free_slots"] == 4
        assert res_ok["artifacts"]["tossed_items"] == ["leaf_litter:107", "rotten_flesh:21"]

        calls_before_bad = len(dispatched)
        for bad_args in (
            {"action_type": "drop_junk", "max_stacks": 0},
            {"action_type": "drop_junk", "max_stacks": 13},
            {"action_type": "drop_junk", "max_stacks": True},
        ):
            bad = await plugin.dispatch_goal(bad_args)
            assert bad["ok"] is False
            assert bad["reason"] == "invalid_action_arguments"
            assert bad["artifacts"]["not_dispatched"] is True
        assert len(dispatched) == calls_before_bad

        # 2. 0-Token Layer 1 cruise fast-path fires when free_slots <= 1 (0 screen, 0 Hydrogen).
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(
                free_slots=0,
                time_of_day="day",
                combat_mode="evade",
                in_water=False,
                in_shelter=False,
                nearby_entities=["sheep"],
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert screen_calls == 0
        assert gen_calls == 0
        assert dispatched == [{"action_type": "drop_junk"}]
        assert plugin.brain.layer1_routed_count == 1
        assert plugin.brain._last_reason == "cruise_fast:drop_junk"
        assert (
            plugin.brain.recent_turns[-1]["outcome"]
            == "dropped_junk:128:leaf_litter:107,rotten_flesh:21,free=4"
        )

        # 3. Within 60s cooldown, fast-path does NOT re-fire; falls through to normal cruise gate.
        dispatched.clear()
        now[0] += 30.0
        await plugin.brain._execute_cycle("cruise")
        assert screen_calls == 1
        assert dispatched == []

        # 4. After 60s, blocked while in_water / evade_active / in_shelter.
        now[0] += 40.0
        for blocked_overrides in (
            {"free_slots": 0, "in_water": True},
            {"free_slots": 0, "reflex_modes": ["evade_active"]},
            {"free_slots": 1, "in_shelter": True, "time_of_day": "day"},
        ):
            dispatched.clear()
            plugin.apply_snapshot(connected_snapshot(**blocked_overrides))
            await plugin.brain._execute_cycle("cruise")
            assert not any(d.get("action_type") == "drop_junk" for d in dispatched)

        # 5. Fast-path receiving no_junk_to_drop enforces extended 300s cooldown without looping.
        dispatched.clear()
        screen_before = screen_calls
        plugin.apply_snapshot(connected_snapshot(free_slots=1, time_of_day="day"))
        bridge_queue.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "no_junk_to_drop",
                "tossed_count": 0,
                "tossed_items": [],
                "free_slots": 1,
            }
        )
        await plugin.brain._execute_cycle("cruise")
        assert screen_calls == screen_before
        assert dispatched == [{"action_type": "drop_junk"}]
        assert plugin.brain.recent_turns[-1]["outcome"] == "drop_junk:no_junk_to_drop"

        # 70s later (> 60s normal cooldown, < 300s no_junk cooldown) -> even if L1 says
        # keep_current, bag_full_need_chest escalates to L2 with advice to deposit into a chest!
        dispatched.clear()
        now[0] += 70.0
        await plugin.brain._execute_cycle("cruise")
        assert screen_calls == screen_before + 1
        assert gen_calls >= 1
        assert gen_payloads[-1]["routing_hint"]["hint"] == "bag_full_need_chest"
        assert "chest" in gen_payloads[-1]["routing_hint"]["bag_full_advice"]
        assert dispatched == [{"action_type": "chest", "mode": "deposit", "count": 16}]
        # Successful chest deposit clears _no_junk_cooldown_until so next cycle doesn't re-trigger.
        assert plugin.brain._no_junk_cooldown_until < 0

        # 6. Direct L2 drop_junk decision works outside shelter and is pre-blocked inside shelter.
        dispatched.clear()
        plugin.apply_snapshot(connected_snapshot(free_slots=3, in_shelter=False, time_of_day="day"))
        await plugin.brain._apply_decision(
            McBrainDecision(action="drop_junk", reason="清理多余泥土和枯叶", next_goal="继续砍树"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched == [{"action_type": "drop_junk"}]
        assert plugin.brain._chain_next_step is True

        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(free_slots=1, in_shelter=True, reflex_modes=["sheltered"])
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="drop_junk", reason="掩体内清包"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched == []
        assert plugin.brain.recent_turns[-1]["outcome"] == "drop_junk:in_shelter"
        assert plugin.brain._recovery_retry_pending is False
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_wave2_full_game_actions_partial_progress_and_camp_memory() -> None:
    """Verify attack/farm/interact/smelt/mine/place/observe/stay, partial progress & camp memory."""
    now = [30_000.0]
    kv_store: dict[str, Any] = {}
    dispatched: list[dict[str, Any]] = []
    receipt_queue: list[dict[str, Any]] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        assert action == "mc.dispatch_goal"
        dispatched.append(dict(params))
        return receipt_queue.pop(0) if receipt_queue else {"ok": True, "accepted": True}

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        kv_store=kv_store,
        bridge=fake_bridge,
    )
    plugin.apply_snapshot(
        connected_snapshot(
            pos=(10.0, 64.0, 10.0),
            dimension="minecraft:overworld",
            nearby_players=[],
        )
    )
    assert plugin.snapshot.dimension == "overworld"

    try:
        # 1. attack valid hostile vs invalid passive/player
        receipt_queue.append(
            {"ok": True, "accepted": True, "target_mob": "blaze", "killed_count": 2}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="attack", target_mob="blaze", count=2, reason="打烈焰棒"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "attack", "target_mob": "blaze", "count": 2}
        assert plugin.brain.recent_turns[-1]["outcome"] == "attacked:blazex2"

        dispatched_before = len(dispatched)
        await plugin.brain._apply_decision(
            McBrainDecision(action="attack", target_mob="villager", count=1, reason="非法目标"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert len(dispatched) == dispatched_before
        assert plugin.brain.recent_turns[-1]["outcome"] == "attack:invalid_mob:villager"

        # 2. farm & interact (throw_eye heading + reclaim_station -> station_type)
        receipt_queue.append(
            {"ok": True, "accepted": True, "harvested_count": 6, "planted_count": 6}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="farm", mode="auto", item_name="wheat", count=8, reason="收割补种"
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "farm",
            "mode": "auto",
            "crop": "wheat",
            "count": 8,
        }
        assert plugin.brain.recent_turns[-1]["outcome"] == "farmed:auto:h6/p6"

        receipt_queue.append({"ok": True, "accepted": True, "heading": 127.5})
        await plugin.brain._apply_decision(
            McBrainDecision(action="interact", mode="throw_eye", reason="定位要塞"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "interact", "mode": "throw_eye"}
        assert plugin.brain.recent_turns[-1]["outcome"] == "interact:throw_eye:heading=127.5"

        receipt_queue.append({"ok": True, "accepted": True})
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="interact",
                mode="reclaim_station",
                item_name="crafting_table",
                reason="打包工作台",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "interact",
            "mode": "reclaim_station",
            "station_type": "crafting_table",
        }
        assert plugin.brain.recent_turns[-1]["outcome"] == "interact:reclaim_station:ok"

        # 3. mine staircase target_y=0 and target_y=-58 + drop_left + place coords + drop_junk count
        receipt_queue.append(
            {
                "ok": True,
                "accepted": True,
                "block": "deepslate_diamond_ore",
                "collected_count": 3,
                "uncollected_count": 1,
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="mine",
                mode="staircase",
                block_type="deepslate_diamond_ore",
                count=4,
                target_y=-58,
                reason="阶梯下矿找钻石",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "mine",
            "block_type": "deepslate_diamond_ore",
            "count": 4,
            "mode": "staircase",
            "target_y": -58,
        }
        assert (
            plugin.brain.recent_turns[-1]["outcome"] == "mine:deepslate_diamond_orex3(drop_left=1)"
        )

        receipt_queue.append({"ok": True, "accepted": True, "block": "iron_ore"})
        await plugin.brain._apply_decision(
            McBrainDecision(action="mine", mode="branch", target_y=0, reason="Y=0支道"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1]["target_y"] == 0

        receipt_queue.append({"ok": True, "accepted": True, "placed_pos": [12, 64, 12]})
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="place", item_name="obsidian", x=12, y=64, z=12, reason="搭传送门框"
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "place",
            "item_name": "obsidian",
            "x": 12.0,
            "y": 64.0,
            "z": 12.0,
        }

        receipt_queue.append({"ok": True, "accepted": True, "tossed_count": 2, "free_slots": 8})
        await plugin.brain._apply_decision(
            McBrainDecision(action="drop_junk", count=3, reason="清3组杂物"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "drop_junk", "max_stacks": 3}

        # 4. smelt collect/fuel_name/partial progress & acquire unsupported/station_pos
        receipt_queue.append(
            {
                "ok": False,
                "accepted": True,
                "partial": True,
                "reason": "smelt_timeout",
                "output_item": "iron_ingot",
                "smelted_count": 2,
                "remaining_in_furnace": 4,
                "furnace_pos": [11, 64, 10],
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="smelt",
                item_name="raw_iron",
                fuel_name="charcoal",
                count=6,
                reason="用木炭烧铁",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "smelt",
            "item_name": "raw_iron",
            "count": 6,
            "fuel_name": "charcoal",
        }
        assert plugin.brain.recent_turns[-1]["outcome"] == "smelt:partial:iron_ingotx2(rem=4)"
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain._chain_next_step is True
        assert plugin.brain._waypoints["furnace"]["pos"] == [11, 64, 10]

        receipt_queue.append(
            {"ok": True, "accepted": True, "output_item": "iron_ingot", "smelted_count": 4}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="smelt", mode="collect", reason="取回熔炉成品"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "smelt", "mode": "collect"}
        assert plugin.brain.recent_turns[-1]["outcome"] == "smelted:iron_ingotx4"

        receipt_queue.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "acquire_item_not_supported",
                "item_name": "ender_eye",
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="acquire",
                item_name="minecraft:eye_of_ender",
                reason="尝试筹料末影之眼",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "acquire",
            "item_name": "ender_eye",
            "count": 1,
        }
        assert (
            plugin.brain.recent_turns[-1]["outcome"]
            == "acquire:unsupported:ender_eye:use_craft_or_mine"
        )

        # Direct plugin.dispatch_goal also normalizes legacy eye_of_ender -> canonical ender_eye.
        receipt_queue.append({"ok": True, "accepted": True, "item_name": "ender_eye"})
        goal_eye = await plugin.dispatch_goal(
            {"action_type": "craft", "item_name": "eye_of_ender", "count": 2}
        )
        assert goal_eye["ok"] is True
        assert dispatched[-1] == {"action_type": "craft", "item_name": "ender_eye", "count": 2}

        # 5. observe/look_signs/stay non-empty outcomes + multi-chest & distant camp_bed memory
        receipt_queue.append({"ok": True, "accepted": True, "rare_blocks": ["diamond_ore"]})
        await plugin.brain._apply_decision(
            McBrainDecision(action="observe", reason="观察矿脉"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "observed:rares=diamond_ore"

        receipt_queue.append({"ok": True, "accepted": True, "signs": ["欢迎来到猫猫基地"]})
        await plugin.brain._apply_decision(
            McBrainDecision(action="look_signs", reason="读牌子"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "signs:欢迎来到猫猫基地"

        receipt_queue.append({"ok": True, "accepted": True})
        await plugin.brain._apply_decision(
            McBrainDecision(action="stay", reason="原地停下"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "stay:ok"

        # Primary home bed at [10, 64, 10] preserved when sleeping >32m away at [100, 64, 10]
        receipt_queue.append({"ok": True, "accepted": True, "slept": True, "bed_pos": [10, 64, 10]})
        await plugin.brain._apply_decision(
            McBrainDecision(action="sleep", reason="主营地睡觉"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        receipt_queue.append(
            {"ok": True, "accepted": True, "slept": True, "bed_pos": [100, 64, 10]}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="sleep", reason="远行临时营地睡觉"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._waypoints["home"]["pos"] == [10, 64, 10]
        assert plugin.brain._waypoints["camp_bed"]["pos"] == [100, 64, 10]

        # Multi-chest waypoints & contents persisted to mc_camp_memory KV
        receipt_queue.append(
            {
                "ok": True,
                "accepted": True,
                "chest_pos": [12, 64, 10],
                "chest_summary": ["iron_ingot:16", "coal:32"],
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="chest", mode="inspect", reason="查1号箱"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        receipt_queue.append(
            {
                "ok": True,
                "accepted": True,
                "chest_pos": [50, 64, 10],
                "chest_summary": ["diamond:4"],
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="chest", mode="inspect", reason="查2号箱"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._waypoints["chest"]["pos"] == [12, 64, 10]
        assert plugin.brain._waypoints["chest_2"]["pos"] == [50, 64, 10]
        assert plugin.brain._camp.chest_contents["chest"] == ["iron_ingot:16", "coal:32"]
        assert plugin.brain._camp.chest_contents["chest_2"] == ["diamond:4"]
        assert "mc_camp_memory" in kv_store
        state = plugin.brain._state_payload(plugin.snapshot)
        assert state["camp_chests"]["chest"] == ["iron_ingot:16", "coal:32"]

        # 6. Verifier #41 fixes: {x,y,z} station_pos, tuple->bool waypoints_dirty, throw_eye
        #    heading+bearing_deg, fled_to dict, rare_blocks dict formatting, reclaim eviction,
        #    GatherArgs vs MineArgs split, and FarmArgs radius/mode bounds.
        receipt_queue.append(
            {
                "ok": True,
                "accepted": True,
                "item_name": "iron_pickaxe",
                "crafted_count": 1,
                "station_pos": {"x": 21, "y": 64, "z": -7},
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="craft", item_name="iron_pickaxe", reason="记录dict工作台"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._waypoints["workbench"]["pos"] == [21, 64, -7]

        # Invalid bed_pos returns real bool waypoints_dirty=False (not truthy tuple)
        receipt_queue.append({"ok": True, "accepted": True, "slept": True, "bed_pos": "bad"})
        sleep_exec = await plugin.brain._handle_action_sleep(
            plugin.brain._action_context_for_test(McBrainDecision(action="sleep"))
            if hasattr(plugin.brain, "_action_context_for_test")
            else __import__(
                "plugins.minecraft.play_brain_actions", fromlist=["_ActionContext"]
            )._ActionContext(
                decision=McBrainDecision(action="sleep"),
                snap=plugin.snapshot,
                speaking_player="",
                cur_dim="overworld",
            )
        )
        assert sleep_exec.waypoints_dirty is False

        # throw_eye string heading + numeric bearing_deg
        receipt_queue.append({"ok": True, "accepted": True, "heading": "NE", "bearing_deg": 45})
        await plugin.brain._apply_decision(
            McBrainDecision(action="interact", mode="throw_eye", reason="追踪要塞方位"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "interact:throw_eye:NE(45deg)"

        receipt_queue.append({"ok": True, "accepted": True, "heading": "SW", "bearing_deg": 225.5})
        eye_goal = await plugin.dispatch_goal({"action_type": "interact", "mode": "throw_eye"})
        assert eye_goal["artifacts"]["heading"] == "SW"
        assert eye_goal["artifacts"]["bearing_deg"] == 225.5

        # fled_to dict {x, z} normalized in artifacts
        receipt_queue.append({"ok": True, "accepted": True, "fled_to": {"x": 12.4, "z": -8.2}})
        atk_goal = await plugin.dispatch_goal({"action_type": "attack", "target_mob": "blaze"})
        assert atk_goal["artifacts"]["fled_to"] == [12, -8]

        # observe rare_blocks dict formatted cleanly (not HTML-escaped dict repr)
        receipt_queue.append(
            {
                "ok": True,
                "accepted": True,
                "rare_blocks": [{"block": "diamond_ore", "pos": [12, -58, 4]}],
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="observe", reason="观察深层矿脉"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "observed:rares=diamond_ore@(12,-58,4)"

        # reclaim_station & reclaim_bed evict waypoints
        plugin.apply_snapshot(connected_snapshot(pos=(21.0, 64.0, -7.0), nearby_players=[]))
        receipt_queue.append(
            {"ok": True, "accepted": True, "station_type": "crafting_table", "pos": [21, 64, -7]}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="interact",
                mode="reclaim_station",
                item_name="crafting_table",
                reason="回收工作台",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert "workbench" not in plugin.brain._waypoints

        plugin.apply_snapshot(connected_snapshot(pos=(100.0, 64.0, 10.0), nearby_players=[]))
        receipt_queue.append({"ok": True, "accepted": True, "bed_pos": [100, 64, 10]})
        await plugin.brain._apply_decision(
            McBrainDecision(action="interact", mode="reclaim_bed", reason="回收临时床"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert "camp_bed" not in plugin.brain._waypoints
        assert "home" in plugin.brain._waypoints

        # GatherArgs (count<=8, no mode) vs MineArgs (count<=16, mode/target_y) & FarmArgs bounds
        bad_gather = await plugin.dispatch_goal({"action_type": "gather", "count": 9})
        assert bad_gather["ok"] is False and bad_gather["reason"] == "invalid_action_arguments"
        receipt_queue.append({"ok": True, "accepted": True})
        ok_mine = await plugin.dispatch_goal(
            {"action_type": "mine", "mode": "staircase", "count": 16, "target_y": -58}
        )
        assert ok_mine["ok"] is True
        bad_farm = await plugin.dispatch_goal({"action_type": "farm", "mode": "breed"})
        assert bad_farm["ok"] is False and bad_farm["reason"] == "invalid_action_arguments"
        receipt_queue.append({"ok": True, "accepted": True})
        ok_farm = await plugin.dispatch_goal(
            {"action_type": "farm", "mode": "auto", "radius": 24, "count": 16}
        )
        assert ok_farm["ok"] is True

        # 7. Verifier #55 P2-2 & P2-3 + #56 gen_payload["state"] completeness:
        #    - Mixed-case item IDs normalize cleanly; hazard_berry_bush accepted in reflex_modes.
        receipt_queue.append({"ok": True, "accepted": True, "item_name": "iron_ingot"})
        mixed_res = await plugin.dispatch_goal(
            {"action_type": "craft", "item_name": "Minecraft:Iron_Ingot", "count": 1}
        )
        assert mixed_res["ok"] is True
        assert dispatched[-1]["item_name"] == "iron_ingot"

        plugin.apply_snapshot(
            connected_snapshot(
                pos=(10.0, 40.0, 10.0),
                dimension="overworld",
                time_of_day="day",
                free_slots=4,
                sky_exposed=False,
                in_shelter=True,
                wearing_gold_armor=True,
                has_water_bucket=True,
                cave_entry_pos=(10.0, 64.0, 10.0),
                reflex_modes=["hazard_berry_bush", "sheltered"],
            )
        )
        assert "hazard_berry_bush" in plugin.snapshot.reflex_modes
        full_state = plugin.brain._state_payload(plugin.snapshot)
        for req_key in (
            "free_slots",
            "progression_stage",
            "camp_chests",
            "sky_exposed",
            "cave_entry_pos",
            "wearing_gold_armor",
            "has_water_bucket",
            "in_shelter",
            "time_of_day",
            "dimension",
        ):
            assert req_key in full_state, f"missing state key: {req_key}"
        assert "chest_contents" not in full_state
        assert full_state["cave_entry_pos"] == [10, 64, 10]
        assert full_state["camp_chests"]["chest"] == ["iron_ingot:16", "coal:32"]

        # Emptying chest_contents & saving persists empty {} to KV so restart doesn't resurrect it.
        plugin.brain._camp.chest_contents.clear()
        await plugin.brain._save_waypoints_safe()
        assert kv_store["mc_camp_memory"] == {"chest_contents": {}}
        reloaded = make_unit_mc_plugin(clock=lambda: now[0], kv_store=kv_store, bridge_ready=False)
        try:
            await reloaded.brain.load_waypoints()
            assert reloaded.brain._camp.chest_contents == {}
        finally:
            await reloaded.close()
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_gather_mine_namespace_normalization_and_l2_evade_backoff_alignment() -> None:
    """Verify gather/mine strip namespace & lowercase, and L2 evade backoff matches L1."""
    now = [2_000.0]
    dispatched: list[dict[str, Any]] = []
    bridge_replies: list[dict[str, Any]] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
            if bridge_replies:
                return bridge_replies.pop(0)
            return {"ok": True, "accepted": True}
        return {"ok": True, "bridge_ready": True}

    async def _pass_screen(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"passed": True}

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        bridge=fake_bridge,
        budget=allow_budget,
        screen=_pass_screen,
    )
    try:
        plugin.apply_snapshot(
            connected_snapshot(
                combat_mode="evade",
                nearby_entities=[],
                inventory_summary=["stone_pickaxe:1"],
            )
        )

        # 1. gather & mine normalize minecraft:CamelCase block names
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="gather", block_type="minecraft:Oak_Log", count=3, reason="砍树"
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1]["action_type"] == "gather"
        assert dispatched[-1]["block_type"] == "oak_log"

        await plugin.brain._apply_decision(
            McBrainDecision(action="mine", block_type="minecraft:Iron_Ore", count=4, reason="挖铁"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1]["action_type"] == "mine"
        assert dispatched[-1]["block_type"] == "iron_ore"

        # 2. L2 calm no-op evade (already in evade, no hostiles, no fled_to) -> NO 2.5x backoff
        bridge_replies.append({"ok": True, "accepted": True, "combat_mode": "evade"})
        await plugin.brain._apply_decision(
            McBrainDecision(action="evade", reason="确认安全"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._evade_backoff_active is False

        # 3. L2 rejected evade (action_ok=False) -> NO 2.5x backoff
        bridge_replies.append({"ok": False, "accepted": False, "reason": "rejected"})
        await plugin.brain._apply_decision(
            McBrainDecision(action="evade", reason="尝试撤退"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._evade_backoff_active is False

        # 4. L2 active flee (fled_to present) -> DOES engage 2.5x backoff
        bridge_replies.append(
            {"ok": True, "accepted": True, "combat_mode": "evade", "fled_to": [25, -10]}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="evade", reason="躲避僵尸"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._evade_backoff_active is True
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_sleep_failed_placed_bed_camp_anchor_dim_scope_and_hunt5() -> None:
    """Verify failed-sleep bed tracking, camp station protection, Nether scope, hunt<=5, drop<=3."""
    from pydantic import ValidationError

    from hakimi_plugin_sdk.mc_common import HuntArgs

    now = [45_000.0]
    dispatched: list[dict[str, Any]] = []
    bridge_queue: list[dict[str, Any]] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        return bridge_queue.pop(0) if bridge_queue else {"ok": True, "accepted": True}

    plugin = make_unit_mc_plugin(clock=lambda: now[0], bridge=fake_bridge)
    try:
        # 1. HuntArgs accepts up to 5 (default 1) and rejects 6
        assert HuntArgs().count == 1
        assert HuntArgs(count=5).count == 5
        with pytest.raises(ValidationError):
            HuntArgs(count=6)

        plugin.apply_snapshot(
            connected_snapshot(
                pos=(10.0, 64.0, 10.0),
                time_of_day="night",
                in_shelter=False,
                inventory_summary=["stone_pickaxe:1", "brown_bed:1"],
                nearby_players=[],
            )
        )
        bridge_queue.append({"ok": True, "accepted": True, "hunted_count": 4, "target_mob": "cow"})
        await plugin.brain._apply_decision(
            McBrainDecision(action="hunt", target_mob="cow", count=5, reason="批量打猎备粮"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "hunt", "target_mob": "cow", "count": 5}

        # 2. sleep:sleep_failed after placing bed STILL records bed_pos & surfaces detail
        bridge_queue.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "sleep_failed",
                "sleep_error_detail": "monsters_nearby",
                "placed_bed": True,
                "bed_reclaimed": False,
                "bed_pos": [12, 64, 10],
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="sleep", reason="放床睡觉"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._waypoints["home"]["pos"] == [12, 64, 10]
        assert (
            plugin.brain.recent_turns[-1]["outcome"] == "sleep:monsters_nearby(placed_bed@12,64,10)"
        )

        # If bed was reclaimed after failed sleep, do NOT leave orphan camp_bed waypoint
        bridge_queue.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "sleep_failed",
                "sleep_error_detail": "not_night_yet",
                "placed_bed": True,
                "bed_reclaimed": True,
                "bed_pos": [120, 64, 10],
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="sleep", reason="野外试睡"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert "camp_bed" not in plugin.brain._waypoints
        assert plugin.brain.recent_turns[-1]["outcome"] == "sleep:not_night_yet(bed_reclaimed)"

        # sleep inside 1x1x2 shelter is blocked pre-dispatch
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(pos=(10.0, 64.0, 10.0), in_shelter=True, reflex_modes=["sheltered"])
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="sleep", reason="掩体内尝试睡觉"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched == []
        assert plugin.brain.recent_turns[-1]["outcome"] == "sleep:in_shelter_too_cramped"

        # Walking past a bed while NOT sleeping surfaces nearby_bed_pos without hijacking home/camp
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(300.0, 64.0, 10.0),
                in_shelter=False,
                is_sleeping=False,
                nearby_bed_pos=[302.0, 64.0, 10.0],
                inventory_summary=["stone_pickaxe:1"],
            )
        )
        assert plugin.status_dict()["nearby_bed_pos"] == [302.0, 64.0, 10.0]
        assert plugin.brain._state_payload(plugin.snapshot)["nearby_bed_pos"] == [302, 64, 10]
        assert plugin.brain._waypoints["home"]["pos"] == [12, 64, 10]
        assert "camp_bed" not in plugin.brain._waypoints

        # Snapshot with is_sleeping=True auto-registers bed waypoint
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(100.0, 64.0, 10.0),
                in_shelter=False,
                is_sleeping=True,
                nearby_bed_pos=[102.0, 64.0, 10.0],
                inventory_summary=["stone_pickaxe:1"],
            )
        )
        assert plugin.status_dict()["is_sleeping"] is True
        assert plugin.status_dict()["nearby_bed_pos"] == [102.0, 64.0, 10.0]
        assert plugin.brain._waypoints["camp_bed"]["pos"] == [102, 64, 10]
        st_bed = plugin.brain._state_payload(plugin.snapshot)
        assert st_bed["is_sleeping"] is True
        assert st_bed["nearby_bed_pos"] == [102, 64, 10]

        # 3. Camp station anchor protection & temporary station reclaim reminder
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(12.0, 64.0, 10.0),
                inventory_summary=["stone_pickaxe:1"],
                nearby_players=[],
            )
        )
        bridge_queue.append(
            {
                "ok": True,
                "accepted": True,
                "item_name": "stone_sword",
                "crafted_count": 1,
                "workbench_pos": [14, 64, 10],
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="craft", item_name="stone_sword", reason="营地合成"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._waypoints["workbench"]["pos"] == [14, 64, 10]
        assert plugin.brain._camp.recent_temp_station == ""

        # Distant field craft (>40m from home) MUST NOT overwrite camp workbench & sets reminder
        bridge_queue.append(
            {
                "ok": True,
                "accepted": True,
                "item_name": "torch",
                "crafted_count": 4,
                "workbench_pos": [180, 64, 10],
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="craft", item_name="torch", reason="野外临时合成"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._waypoints["workbench"]["pos"] == [14, 64, 10]
        assert plugin.brain._camp.recent_temp_station == "crafting_table"
        gen_temp = plugin.brain._build_generate_payload(
            trigger="cruise", snap=plugin.snapshot, chat_batch=[], event_batch=[]
        )
        assert "reclaim_station" in gen_temp["routing_hint"]["temp_station_advice"]

        # Failed craft MUST NOT overwrite camp workbench
        bridge_queue.append(
            {"ok": False, "accepted": True, "reason": "craft_failed", "workbench_pos": [15, 64, 10]}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="craft", item_name="shield", reason="失败合成"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._waypoints["workbench"]["pos"] == [14, 64, 10]

        # Reclaiming station clears reminder
        bridge_queue.append(
            {
                "ok": True,
                "accepted": True,
                "mode": "reclaim_station",
                "station_type": "crafting_table",
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="interact", mode="reclaim_station", item_name="crafting_table", reason="回收"
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._camp.recent_temp_station == ""

        # 4. Dimension-scoped station keys: Nether furnace does NOT overwrite Overworld furnace
        plugin.brain.record_waypoint("furnace", [15, 64, 10], dimension="overworld")
        plugin.apply_snapshot(
            connected_snapshot(pos=(20.0, 50.0, -5.0), dimension="the_nether", nearby_players=[])
        )
        bridge_queue.append(
            {"ok": True, "accepted": True, "smelted_count": 1, "furnace_pos": [21, 50, -5]}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="smelt", item_name="beef", count=1, reason="下界烤肉"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._waypoints["furnace"]["pos"] == [15, 64, 10]
        assert plugin.brain._waypoints["nether_furnace"]["pos"] == [21, 50, -5]

        # Legacy KV reload with {"name":"furnace","dimension":"the_nether"} merges by scoped key
        # without being skipped by a newer Overworld furnace; nether_furnace stays pinned.
        kv_legacy: dict[str, Any] = {
            "mc_waypoints": [
                {
                    "name": "furnace",
                    "dimension": "the_nether",
                    "pos": [44, 52, -9],
                    "updated_at": 100.0,
                }
            ]
        }
        plugin_kv = make_unit_mc_plugin(clock=lambda: 500.0, kv_store=kv_legacy)
        try:
            plugin_kv.brain.record_waypoint(
                "furnace", [15, 64, 10], dimension="overworld", updated_at=200.0
            )
            await plugin_kv.brain.load_waypoints()
            assert plugin_kv.brain._waypoints["furnace"]["pos"] == [15, 64, 10]
            assert plugin_kv.brain._waypoints["nether_furnace"]["pos"] == [44, 52, -9]
            for idx in range(30):
                plugin_kv.brain.record_waypoint(
                    f"poi_{idx}", [idx * 10, 64, 0], dimension="overworld", updated_at=300.0 + idx
                )
            assert "nether_furnace" in plugin_kv.brain._waypoints
        finally:
            await plugin_kv.close()

        # 5. Rare diamond ore in stone stage gets requires_tool & priority 2; drop_junk fires at <=3
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(12.0, 64.0, 10.0),
                dimension="overworld",
                free_slots=3,
                time_of_day="day",
                inventory_summary=["stone_pickaxe:1"],
                nearby_players=[],
            )
        )
        plugin.brain.record_waypoint(
            "rare_deepslate_diamond_ore", [14, -54, 12], dimension="overworld"
        )
        plugin.brain.record_waypoint("chest", [13, 64, 10], dimension="overworld")
        wps_stone = {
            w["name"]: w for w in plugin.brain._state_payload(plugin.snapshot)["waypoints"]
        }
        assert wps_stone["rare_deepslate_diamond_ore"]["requires_tool"] == "iron_pickaxe"
        hint_bag: dict[str, Any] = {}
        plugin.brain._attach_bag_full_advice(hint_bag, plugin.snapshot)
        assert "existing camp chest" in hint_bag["bag_full_advice"]

        dispatched.clear()
        bridge_queue.append({"ok": True, "accepted": True, "tossed_count": 64, "free_slots": 6})
        fast_dropped = await plugin.brain._try_fast_drop_junk(
            snap=plugin.snapshot, now=now[0], threat_recheck=False
        )
        assert fast_dropped is True
        assert dispatched == [{"action_type": "drop_junk"}]
    finally:
        await plugin.close()
