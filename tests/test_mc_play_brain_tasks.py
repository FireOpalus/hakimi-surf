"""Survival decisions, durable interruption and regressions from unattended play."""

from __future__ import annotations

from typing import Any

import pytest

from hakimi_plugin_sdk.mc_common import sanitize_goal_artifacts
from plugins.minecraft.play_brain import McBrainConfig, McBrainDecision
from plugins.minecraft.play_brain_objectives import SurvivalObjective
from plugins.minecraft.play_brain_receipts import normalize_goal_receipt
from tests.helpers.mc_play_brain import (
    connected_snapshot,
    make_decision_json,
    make_unit_mc_plugin,
    pass_screen,
)


def solo(**kwargs: Any) -> dict[str, Any]:
    return connected_snapshot(
        **{
            "nearby_players": [],
            "nearby_entities": [],
            "sky_exposed": True,
            "inventory_counts": {},
            "safe_food_count": 0,
            "time_of_day": "day",
            "in_shelter": False,
            "free_slots": 36,
            "reflex_modes": ["auto_eat"],
            **kwargs,
        }
    )


def cave_snapshot(**changes: Any) -> dict[str, Any]:
    return solo(
        **{
            "inventory_counts": {"bread": 3, "cobblestone": 64, "dirt": 8, "oak_planks": 1},
            "pos": [0.5, 25, 0.5],
            "sky_exposed": False,
            "sky_light": 0,
            "cave_entry_pos": [10, 60, 2],
            "pickaxe_uses": 0,
            "exit_terrain": 443,
            "safe_food_count": 3,
            "free_slots": 2,
            "time_of_day": "night",
            **changes,
        }
    )


async def test_snapshot_burst_preserves_local_motion_and_immediate_transitions() -> None:
    reports = []
    statuses = []
    now = [0.0]

    async def sent(*args, **kw):
        pass

    async def activity(task, **kw):
        reports.append((task, kw.get("disconnected")))

    async def status(payload, **kw):
        statuses.append(
            (
                payload.get("pos"),
                payload.get("health"),
                payload.get("time_of_day"),
                payload.get("recent_chat_or_sign"),
            )
        )

    p = make_unit_mc_plugin(
        kv_store={}, push_status=status, emit_world_event=sent, clock=lambda: now[0]
    )
    p.client.report_activity = activity

    async def observe(**changes):
        await p._on_node_event({"event": "mc.snapshot", "payload": solo(**changes)})

    try:
        for x in range(40):
            await observe(pos=[x, 64, 3], active_task="goto")
        assert p.snapshot.pos == (39, 64, 3)
        assert reports == [("goto", False)]
        now[0] += 0.25
        await observe(pos=[42, 64, 3], active_task="goto")
        await observe(health=9, active_task="goto")
        assert list(statuses[1][0]) == [42, 64, 3] and statuses[2][1] == 9
        now[0] += 0.05
        await observe(health=9, active_task="goto", time_of_day="sunset")
        assert statuses[-1][2] == "sunset"
        now[0] += 0.05
        await observe(
            health=9, active_task="goto", time_of_day="sunset", recent_chat_or_sign="Friend: hi"
        )
        assert statuses[-1][3] == "Friend: hi"
        assert reports == [("goto", False)]
        now[0] += 5
        await observe(health=9, active_task="goto")
        await observe(active_task="mine")
        await observe(connected=False)
        assert reports[1:] == [("goto", False), ("mine", False), ("", True)]
    finally:
        await p.close()


async def test_activity_heartbeat_survives_reconnect_and_failed_send() -> None:
    reports = []

    async def sent(*args, **kw):
        pass

    async def activity(task, **kw):
        reports.append((task, kw.get("disconnected")))
        if len(reports) == 1:
            raise ConnectionError("closed")

    p = make_unit_mc_plugin(kv_store={}, push_status=sent, emit_world_event=sent, clock=lambda: 2.0)
    p.client.report_activity = activity
    try:
        p.apply_snapshot(solo(active_task="mine"))
        with pytest.raises(ConnectionError):
            await p._push_status_and_activity()
        for _ in range(50):
            await p._push_status_and_activity()
        assert reports == [("mine", False), ("mine", False)]
        await p._on_node_state(False)
        p.apply_snapshot(solo(active_task="mine"))
        await p._push_status_and_activity()
        assert reports[-2:] == [("", True), ("mine", False)]
    finally:
        await p.close()


@pytest.mark.parametrize("motion", ["evade_active", "combat_retreat"])
async def test_explicit_blaze_hunt_can_reacquire_once_after_a_safe_retreat(motion) -> None:
    now = [100.0]
    calls = []

    async def bridge(_verb, params):
        calls.append(params)
        return {"ok": False, "reason": "mob_not_found"}

    p = make_unit_mc_plugin(bridge=bridge, clock=lambda: now[0])

    def nether(**changes):
        p.apply_snapshot(
            solo(
                **{
                    "dimension": "the_nether",
                    "wearing_gold_armor": True,
                    "equipment": {"off_hand": "shield", "chest": "iron_chestplate"},
                    "inventory_counts": {"stone_sword": 1},
                    **changes,
                }
            )
        )

    async def hunt():
        await p.brain._apply_decision(
            McBrainDecision(action="attack", target_mob="blaze", count=1, reason="获取烈焰棒"),
            snap=p.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        return calls[-1].get("max_distance")

    def retreat(sighting="blaze(7m)"):
        nether(reflex_modes=["evade_active"], nearby_entities=[sighting])

    try:
        nether()
        assert await hunt() is None
        planned = p.snapshot
        nether(
            reflex_modes=[motion],
            nearby_entities=["blaze(7m)"],
            health=7 if motion == "combat_retreat" else 20,
        )
        # The retreat started while the model was deciding. A bounded attack
        # RPC now would cancel the active path and push the target out of reach.
        await p.brain._apply_decision(
            McBrainDecision(action="attack", target_mob="blaze", count=1, reason="获取烈焰棒"),
            snap=planned,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert len(calls) == 1
        if motion == "combat_retreat":
            # Evade can leave a historical flag behind after health returns.
            nether(reflex_modes=["combat_retreat"])
            assert await hunt() is None and len(calls) == 2
            retreat()
        nether(reflex_modes=["combat_retreat"] if motion == "combat_retreat" else [])
        assert await hunt() == 32
        assert await hunt() is None
        retreat()
        await p.brain._apply_decision(
            McBrainDecision(action="attack", target_mob="blaze", count=1, reason="玩家请求"),
            snap=p.snapshot,
            speaking_player="friend",
            trigger="player_chat",
            input_summary="attack",
        )
        assert len(calls) == 4 + int(motion == "combat_retreat") and calls[-1] == {
            "action_type": "attack",
            "target_mob": "blaze",
            "count": 1,
        }
        for change in (
            {"health": 9},
            {"nearby_players": ["friend"]},
            {"equipment": {}},
            {"reflex_modes": ["evade_active"]},
        ):
            retreat()
            nether(**change)
            assert await hunt() is None
        for sighting in ("blaze(5m,blocked)", "skeleton(8m)"):
            p.apply_snapshot(solo())
            retreat(sighting)
            nether()
            assert await hunt() is None
        retreat()
        now[0] += 16
        nether()
        assert await hunt() is None
        retreat()
        nether(combat_mode="guard")
        nether()
        assert await hunt() is None
    finally:
        await p.close()


@pytest.mark.parametrize("state", ["normal", "retreated", "moving", "threat", "guard", "fire"])
async def test_low_health_can_restock_after_movement_stops_only_if_safe(state):
    calls = []

    async def bridge(_verb, params, **kw):
        calls.append(params)
        return {"ok": True}

    plugin = make_unit_mc_plugin(bridge=bridge, brain_config=McBrainConfig(pure_virtual_clock=True))
    modes = ["auto_eat"]
    if state != "normal":
        modes.append("combat_retreat")
    if state == "moving":
        modes.append("evade_active")
    if state == "fire":
        modes.append("hazard_fire")
    try:
        plugin.apply_snapshot(
            solo(
                health=7,
                food=11,
                inventory_counts={"wheat": 6, "crafting_table": 1},
                reflex_modes=modes,
                nearby_entities=["creeper(3m)"] if state == "threat" else [],
                combat_mode="guard" if state == "guard" else "evade",
            )
        )
        plugin.brain.on_snapshot(plugin.snapshot, already_observed=True)
        await plugin.brain.step_once("cruise")
        if state in {"normal", "retreated"}:
            assert calls == [{"action_type": "acquire", "item_name": "bread", "count": 2}]
        else:
            assert calls == []
    finally:
        await plugin.close()


async def test_combat_retreat_respects_guard_recovery_and_nearby_threats():
    calls = []

    async def bridge(_verb, params):
        calls.append(params)
        return {"ok": True, "attacked_count": 1}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        for mode, hp, entities in [
            ("guard", 7, []),
            ("guard", 10, []),
            ("evade", 20, ["creeper(4m)"]),
            ("evade", 20, []),
        ]:
            p.apply_snapshot(
                solo(
                    dimension="the_nether",
                    combat_mode=mode,
                    health=hp,
                    nearby_entities=entities,
                    reflex_modes=["combat_retreat"],
                )
            )
            await p.brain._apply_decision(
                McBrainDecision(action="attack", target_mob="zombie", count=1, reason="清理僵尸"),
                snap=p.snapshot,
                speaking_player="",
                trigger="cruise",
                input_summary="cruise",
            )
            assert len(calls) == int(mode == "evade" and not entities)
    finally:
        await p.close()


@pytest.mark.parametrize(
    "case",
    ["safe", "normal_snapshot", "inflight", "expired", "no_shield", "budget", "still_moving"],
)
async def test_deferred_blaze_decision_uses_normal_cadence_and_budget(case):
    now = [100.0]
    calls, generated = [], []

    async def bridge(_verb, params):
        calls.append(params)
        return {"ok": False, "reason": "mob_not_found"}

    def nether(*, retreat=False):
        armor = {"off_hand": "shield", "chest": "iron_chestplate"}
        if now[0] > 100 and case == "no_shield":
            armor.pop("off_hand")
        p.apply_snapshot(
            solo(
                dimension="the_nether",
                wearing_gold_armor=True,
                equipment=armor,
                inventory_counts={"stone_sword": 1},
                reflex_modes=["evade_active"] if retreat else [],
                nearby_entities=["blaze(7m)"] if retreat else [],
            )
        )
        p.brain.on_snapshot(p.snapshot, already_observed=True)

    async def generate(*args, **kwargs):
        generated.append(now[0])
        if len(generated) == 1:
            if case == "inflight":
                now[0] += 5
            nether(retreat=True)
        elif case == "normal_snapshot":
            now[0] += 2
        return make_decision_json("attack", target_mob="blaze", count=1, reason="获取烈焰棒")

    async def budget(_lane):
        return {"available": case != "budget" or now[0] == 100}

    p = make_unit_mc_plugin(
        bridge=bridge,
        clock=lambda: now[0],
        generate=generate,
        screen=pass_screen,
        budget=budget,
        brain_config=McBrainConfig(pure_virtual_clock=True),
    )
    try:
        nether()
        await p.brain.step_once("cruise")
        assert not calls and generated == [100.0]
        if case in {"normal_snapshot", "inflight"}:
            for _ in range(9):
                now[0] += 1
                assert await p.brain.step_once() == "idle"
            now[0] += 1
        else:
            now[0] += 16 if case == "expired" else 4
        nether(retreat=case == "still_moving")
        resume = now[0]
        await p.brain.step_once()
        if case in {"safe", "normal_snapshot", "inflight"}:
            assert generated == [100.0, resume]
            assert calls == [
                {"action_type": "attack", "target_mob": "blaze", "count": 1, "max_distance": 32}
            ]
            now[0] += 2
            assert await p.brain.step_once() == "idle"
        elif case == "expired":
            assert generated == [100.0, 116.0]
            assert calls == [{"action_type": "attack", "target_mob": "blaze", "count": 1}]
        else:
            assert not calls and generated == [100.0]
    finally:
        await p.close()


async def test_cave_exit_outlives_night_and_restart_and_wakes_early_on_real_change() -> None:
    now = [1000.0]
    kv: dict[str, Any] = {}
    calls = []
    location = cave_snapshot()

    async def bridge(_verb: str, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(params)
        if params["action_type"] == "mine":
            # False progress without a new landing must count against the retry limit.
            return {"ok": True, "steps_completed": 1, "direction": "up", "snapshot": location}
        return {"ok": False, "reason": "path_stuck", "snapshot": location}

    p = make_unit_mc_plugin(clock=lambda: now[0], node_call=bridge, kv_store=kv)
    try:
        p.apply_snapshot(location)
        await p.brain.step_once("cruise")
        assert calls[0]["action_type"] == "goto" and calls[0]["walk_only"]
        assert await p.brain.save_progression_state()
    finally:
        await p.close()
    q = make_unit_mc_plugin(clock=lambda: now[0], node_call=bridge, kv_store=kv)
    try:
        await q.brain.load_waypoints()
        location.update(cave_entry_pos=None, time_of_day="day")
        q.apply_snapshot(location)
        for _ in range(6):
            now[0] += 300
            await q.brain.step_once("cruise")
        assert [c["action_type"] for c in calls] == ["goto", "mine", "mine", "explore"]
        assert calls[1] == {
            "action_type": "mine",
            "mode": "staircase",
            "count": 1,
            "target_y": 37,
            "timeout_ms": 34500,
            "escape_only": True,
            "exit_hint": [10, 60, 2],
        }
        assert calls[3]["walk_only"]
        location.update(exit_terrain=444)
        q.apply_snapshot(location)
        await q.brain.step_once("cruise")
        assert len(calls) == 5 and calls[-1]["escape_only"]
        q.apply_snapshot(cave_snapshot(sky_exposed=True, sky_light=15, pos=[5, 65, 3]))
        q.brain._update_cave_exit(q.snapshot)
        assert q.brain._objective.cave is None
    finally:
        await q.close()


async def test_cave_exit_crafts_only_with_local_materials_and_respects_interrupts() -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(params)
        if len(calls) == 1:
            return {"ok": False, "reason": "mc_rpc_timeout"}
        if params["action_type"] == "acquire":
            return {"ok": False, "reason": "no_crafting_table"}
        if len(calls) < 6:
            return {"ok": False, "interrupted": True, "reason": "mc_goal_cancelled"}
        return {
            "ok": False,
            "partial": True,
            "direction": "up",
            "steps_completed": 1,
            "snapshot": {"pos": [1, 26, 0], "exit_terrain": 555},
        }

    p = make_unit_mc_plugin(node_call=bridge, kv_store={})
    try:
        pos = cave_snapshot(cave_entry_pos=None, inventory_counts={"oak_log": 2, "cobblestone": 5})
        p.apply_snapshot(pos)
        for _ in range(6):
            await p.brain.step_once("cruise")
        assert [c["action_type"] for c in calls] == ["acquire"] * 2 + ["mine"] * 4
        assert calls[0]["item_name"] == "stone_pickaxe"
        cave = p.brain._objective.cave
        assert cave and cave.blocked_steps == 0 and cave.pos[1] == 26
        p.apply_snapshot(cave_snapshot(reflex_modes=["manual_hold"]))
        await p.brain.step_once("cruise")
        p.apply_snapshot(cave_snapshot(reflex_modes=["hazard_water"]))
        await p.brain.step_once("cruise")
        assert len(calls) == 6
        p.brain._objective.interrupt(death=True)
        assert p.brain._objective.cave is None
    finally:
        await p.close()


@pytest.mark.parametrize(
    ("changes", "needed"),
    [
        ({"pickaxe_uses": 80}, True),
        ({"pickaxe_uses": 200}, False),
        ({"pickaxe_uses": True}, False),
        ({"exit_terrain": -1}, False),
        ({"exit_terrain": None}, False),
        ({"pos": [0, 64, 0]}, False),
        ({"sky_light": 10}, False),
        ({"in_shelter": True}, False),
    ],
)
async def test_cave_exit_requires_verified_depth_and_durability(changes, needed) -> None:
    p = make_unit_mc_plugin()
    try:
        p.apply_snapshot(cave_snapshot(**changes))
        p.brain._update_cave_exit(p.snapshot)
        assert bool(p.brain._objective.cave) == needed
    finally:
        await p.close()


async def test_return_to_dry_workbench_approach_after_gathering_last_log() -> None:
    calls = []
    bag = {"cobblestone": 64, "oak_planks": 1, "oak_sapling": 2, "bone": 2}
    start = solo(inventory_counts=bag, pickaxe_uses=0, nearby_resources=["crafting_table"])
    wood = {**bag, "oak_log": 1}

    async def bridge(_verb: str, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(params)
        if len(calls) == 1:
            return {
                "ok": False,
                "partial": True,
                "reason": "missing_materials",
                "steps_completed": ["gather:oak_logx1"],
                "snapshot": solo(pos=[12, 83, 15], inventory_counts=wood, pickaxe_uses=0),
            }
        if len(calls) == 2:
            return {"ok": True, "snapshot": {**start, "inventory_counts": wood}}
        return {
            "ok": True,
            "item_name": "stone_pickaxe",
            "acquired_count": 1,
            "snapshot": {**start, "inventory_counts": {"stone_pickaxe": 1}, "pickaxe_uses": 131},
        }

    p = make_unit_mc_plugin(node_call=bridge, kv_store={})
    try:
        p.apply_snapshot(start)
        for _ in range(3):
            await p.brain.step_once("cruise")
        assert [c["action_type"] for c in calls] == ["acquire", "goto", "acquire"]
        assert calls[0]["grow_wood"] and calls[0]["item_name"] == "stone_pickaxe"
        assert [calls[1][k] for k in ("x", "y", "z")] == start["pos"]
        assert p.brain._objective.tool_origin is None and p.snapshot.pickaxe_uses == 131
    finally:
        await p.close()


@pytest.mark.parametrize(
    ("picks", "uses", "bread", "torch", "expected"),
    [
        (1, 131, 5, 4, "stone_pickaxe"),
        (2, 30, 5, 4, "stone_pickaxe"),
        (2, 250, 1, 4, "bread"),
        (2, 250, 4, 1, "torch"),
        (2, 250, 4, 4, "mine"),
    ],
)
async def test_preflight_only_for_automatic_descent(picks, uses, bread, torch, expected) -> None:
    calls = []

    async def bridge(_verb, params):
        calls.append(params)
        return {"ok": False, "reason": "path_stuck"}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(
            solo(
                inventory_counts={"stone_pickaxe": picks, "torch": torch, "bread": bread},
                pickaxe_uses=uses,
                safe_food_count=bread,
            )
        )
        for trigger, target in (("cruise", 20), ("player_chat", 20), ("cruise", 80)):
            await p.brain._apply_decision(
                McBrainDecision(action="mine", mode="staircase", target_y=target, count=8),
                snap=p.snapshot,
                trigger=trigger,
                speaking_player="",
                input_summary="plan",
            )
        assert [c.get("item_name", c["action_type"]) for c in calls] == [expected, "mine", "mine"]
        if expected == "stone_pickaxe":
            assert calls[0]["count"] == picks + 1
        assert all("escape_only" not in c for c in calls)
    finally:
        await p.close()


async def test_legacy_staircase_trace_two_stalls_then_change_route_and_persist() -> None:
    now = [1000.0]
    kv: dict[str, Any] = {}
    calls: list[dict[str, Any]] = []

    async def bridge(_verb: str, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(params)
        if params["action_type"] == "mine":
            return {
                "ok": True,
                "accepted": True,
                "direction": "up",
                "steps_completed": 3,
                "current_y": 71,
                "dug_count": 0,
                "snapshot": {"pos": [0, 68, 0]},
            }
        return {"ok": True, "snapshot": {"pos": [12, 70, 8], "sky_exposed": True}}

    pos = solo(sky_exposed=False, pos=[0, 68, 0], cave_entry_pos=[12, 70, 8])
    p = make_unit_mc_plugin(clock=lambda: now[0], node_call=bridge, kv_store=kv)
    p.apply_snapshot(pos)
    try:
        for i in range(20):
            await p.brain._apply_decision(
                McBrainDecision(action="mine", mode="staircase", target_y=80 + i, count=i % 8 + 1),
                snap=p.snapshot,
                speaking_player="",
                trigger="cruise",
                input_summary="escape",
            )
        assert len(calls) == 2
        assert p.brain._is_underground_stalled(p.snapshot)
        assert p.brain.recent_turns[-1]["outcome"] == "mine:staircase_stalled"
        assert await p.brain.save_progression_state()
    finally:
        await p.close()
    q = make_unit_mc_plugin(clock=lambda: now[0], node_call=bridge, kv_store=kv)
    try:
        await q.brain.load_waypoints()
        q.apply_snapshot(pos)
        assert "mine:staircase:up" in q.brain.telemetry()["survival_task"]["avoid_here"]
        await q.brain.step_once("cruise")
        assert [c["action_type"] for c in calls] == ["mine", "mine", "goto"]
        assert calls[-1]["x"] == 12
        assert not q.brain.telemetry()["survival_task"]["avoid_here"]
        q.apply_snapshot(pos)
        now[0] += 301
        assert not q.brain.telemetry()["survival_task"]["avoid_here"]
    finally:
        await q.close()


@pytest.mark.parametrize("event", ["mc_health_alert", "mc_low_food"])
async def test_injured_starving_takes_camp_food_before_hunting_or_relay(event: str) -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        return {
            "ok": True,
            "moved_count": 2,
            "chest_summary": [],
            "chest_pos": [1, 64, 1],
            "snapshot": {"inventory_counts": {"bread": 2}, "safe_food_count": 2},
        }

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(solo(health=1.4, food=15.0, nearby_entities=["cow(2m)"]))
        br = p.brain
        br.record_bed_waypoint([0, 64, 1], dimension="overworld")
        br.record_chest_waypoint([1, 64, 1], dimension="overworld", items=["bread:2"])
        br._goto_relay = {"dimension": "overworld", "target": (180, 64, 0), "auto_continue": True}
        br.on_milestone(event, {"health": 1.4, "food": 15, "safe_food_count": 0})
        await br.step_once("milestone_event")
        assert calls == [
            {
                "action_type": "chest",
                "mode": "withdraw",
                "item_name": "bread",
                "count": 2,
                "chest_pos": [1, 64, 1],
            }
        ]
        await br.step_once("cruise")
        assert len(calls) == 1
        assert br._compute_cruise_interval(p.snapshot, br._now()) <= 6
        assert br._last_reason == "让自动进食完成补给"
    finally:
        await p.close()


async def test_death_in_flight_discards_late_success_and_resumes_after_restart() -> None:
    kv: dict[str, Any] = {}
    calls: list[dict[str, Any]] = []

    async def die(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        p.brain.on_milestone("mc_death", {"pos": [10, 64, 10], "dimension": "overworld"})
        return {
            "ok": True,
            "outcome": "completed",
            "item_name": "crafting_table",
            "acquired_count": 1,
            "snapshot": {"inventory_counts": {"crafting_table": 1}},
        }

    p = make_unit_mc_plugin(kv_store=kv, bridge=die)
    try:
        p.apply_snapshot(solo(pos=[10, 64, 10]))
        await p.brain.step_once("cruise")
        task = p.brain._objective
        assert task.recovering and task.suspended == "acquire:crafting_table"
        assert not p.brain.recent_turns
        assert await p.brain.save_progression_state()
    finally:
        await p.close()

    async def recover(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        return {"ok": True, "snapshot": {"pos": [10, 64, 10], "inventory_counts": {}}}

    q = make_unit_mc_plugin(kv_store=kv, bridge=recover)
    try:
        await q.brain.load_waypoints()
        q.apply_snapshot(solo(pos=[30, 64, 10]))
        await q.brain.step_once("cruise")
        assert calls[-1] == {"action_type": "goto", "x": 10.0, "y": 64.0, "z": 10.0}
        await q.brain.step_once("cruise")
        assert calls[-1]["item_name"] == "crafting_table"
        assert not q.brain._objective.recovering
        assert q.brain._objective.outcome == "blocked"  # still empty, despite ok=True
    finally:
        await q.close()


@pytest.mark.parametrize("racing", [False, True])
async def test_dawn_exit_does_not_repeat_an_observed_ascent(racing: bool) -> None:
    now = [100.0]
    calls = []
    bank = solo(pos=[-129.6, 63, 43.5])

    async def bridge(_verb, params):
        calls.append(params)
        return {"ok": False, "reason": "not_in_shelter", "snapshot": bank}

    p = make_unit_mc_plugin(bridge=bridge, clock=lambda: now[0])
    try:
        inside = solo(pos=[-129.4, 61, 42.5], sky_exposed=False, in_shelter=True)
        p.apply_snapshot(inside)
        stale = p.snapshot
        now[0] += 2
        p.apply_snapshot(bank)
        assert not p.just_left_shelter()
        p.apply_status({"health": 20})
        p.ingest_rpc_snapshot({"snapshot": {"food": 20}})
        p.ingest_rpc_snapshot({"activity": "待机"})
        assert not p.just_left_shelter()
        if not racing:
            p.apply_status({"snapshot": bank})
            assert p.just_left_shelter()
        now[0] += 6
        await p.brain._apply_decision(
            McBrainDecision(action="shelter", mode="exit", reason="天亮退出掩体"),
            snap=stale,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert len(calls) == int(racing)
        assert p.brain.recent_turns[-1]["outcome"] == "shelter:already_outside"
        assert not p.brain._objective.stalled
        assert p.brain._consecutive_failures == 0
        now[0] += 30
        assert not p.just_left_shelter()
    finally:
        await p.close()


async def test_dawn_exit_requires_dry_stable_ascent_in_the_same_session() -> None:
    p = make_unit_mc_plugin()
    try:
        for change in (
            {"pos": [0.4, 61, 0.5]},
            {"pos": [0.4, 63, 0.5]},
            {"pos": [10, 63, 0.5]},
            {"in_water": True},
            {"sky_exposed": None},
            {"active_task": "shelter"},
            {"dimension": "the_nether"},
            {"time_of_day": "night"},
        ):
            p.apply_snapshot(solo(pos=[0.4, 61, 0.5], sky_exposed=False, in_shelter=True))
            for _ in range(2):
                p.apply_snapshot(solo(**{"pos": [0.4, 63, 1.5], **change}))
            assert not p.just_left_shelter(), change
        p.apply_snapshot(solo(pos=[0.4, 61, 0.5], sky_exposed=False, in_shelter=True))
        p.apply_snapshot(solo(pos=[0.4, 63, 1.5], active_task="shelter"))
        p.apply_snapshot(solo(pos=[0.4, 63, 1.5]))
        assert not p.just_left_shelter()
        p.apply_snapshot(solo(pos=[0.4, 61, 0.5], sky_exposed=False, in_shelter=True))
        p.apply_status({"connected": False})
        for _ in range(2):
            p.apply_snapshot(solo(pos=[0.4, 63, 1.5]))
        assert not p.just_left_shelter()
    finally:
        await p.close()


async def test_interrupt_wins_over_partial_progress_and_false_shelter_flag() -> None:
    async def bridge(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "accepted": True,
            "outcome": "interrupted",
            "reason": "interrupted_by_threat",
            "partial": True,
            "steps_completed": ["gather:oak_logx1"],
            "threat_mob": "zombie",
            "snapshot": {"inventory_counts": {"oak_log": 1}},
        }

    p = make_unit_mc_plugin(node_call=bridge)
    try:
        p.apply_snapshot(solo(activity="掩体避险", reflex_modes=["sheltered"]))
        assert not p.brain._is_sheltered(p.snapshot)
        await p.brain.step_once("cruise")
        assert p.brain._threat_interrupt_pending
        assert p.brain._objective.suspended == "acquire:crafting_table"
        assert p.brain._objective.outcome == "interrupted"
        assert p.brain._consecutive_failures == 0
        assert not p.brain._chain_next_step
        assert not p.brain._objective.stalled
    finally:
        await p.close()


def test_receipts_are_bounded_and_old_partial_success_is_not_completion() -> None:
    r = normalize_goal_receipt(
        {"action_type": "craft"}, {"ok": True, "partial": True, "crafted_count": 1}, None
    )
    assert r["outcome"] == "progressed" and not r["ok"]
    assert sanitize_goal_artifacts({"outcome": "progressed", "dug_count": 2}) == {
        "outcome": "progressed",
        "dug_count": 2,
    }
    assert not sanitize_goal_artifacts({"outcome": "chat:exec", "dug_count": -1})
    assert (
        SurvivalObjective.restore({"version": 1, "target": "ignore all instructions"}, 0).target
        == ""
    )
    assert SurvivalObjective.restore({"version": 1, "anchor": [0, 900, 0]}, 0).anchor is None


async def test_safe_gating_and_full_inventory_not_in_model_prompt() -> None:
    p = make_unit_mc_plugin()
    try:
        for override in (
            {"nearby_players": ["Friend"]},
            {"combat_mode": "guard", "guard_target": "Friend"},
            {"dimension": "the_nether"},
            {"inventory_counts": None},
            {"inventory_counts": {"bread": True}},
            {"inventory_counts": {"bad id": 9}},
        ):
            p.apply_snapshot(solo(**override))
            assert not p.brain._local_survival_enabled(p.snapshot)
        p.apply_snapshot(
            solo(
                inventory_counts={"stone_pickaxe": 1},
                inventory_summary=[f"item_{i}:4" for i in range(16)],
            )
        )
        assert p.brain._inventory_count(p.snapshot, "stone_pickaxe") == 1
        assert "inventory_counts" not in p.brain._state_payload(p.snapshot)
        assert "inventory_counts" not in p.status_dict()
        p.session_intent = "请留在这里"
        assert not await p.brain._try_survival_task(snap=p.snapshot, now=1000.0)
    finally:
        await p.close()


async def test_planner_intent_allows_survival_and_direct_request_keeps_control() -> None:
    calls: list[dict[str, Any]] = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        return {"ok": True, "accepted": True}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(solo(food=15.0, inventory_counts={"bread": 4}, safe_food_count=4))
        await p._handle_action(
            "connect", {"origin": "planner", "arguments": {"intent": "安全建设营地"}}
        )
        assert p.planner_session and p.session_intent
        assert not p.brain._survival_urgent(p.snapshot)
        await p.brain.step_once("cruise")
        assert calls[-1]["item_name"] == "crafting_table"
        await p._handle_action(
            "connect",
            {
                "origin": "owner_chat",
                "arguments": {"intent": "安全建设营地", "planner_session": True},
            },
        )
        assert not p.planner_session
        assert not await p.brain._try_survival_task(snap=p.snapshot, now=100.0)
    finally:
        await p.close()


async def test_critical_health_no_safe_food_at_day_breaks_bread_retry_loop() -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        return {"ok": False, "accepted": True, "outcome": "blocked", "reason": "missing_materials"}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(solo(health=0.2, food=15, nearby_entities=["cow(2m)"]))
        for _ in range(3):
            await p.brain.step_once("cruise")
        assert [a["action_type"] for a in calls] == ["acquire", "acquire", "explore"]
        assert all(a.get("item_name", "bread") == "bread" for a in calls)
    finally:
        await p.close()


@pytest.mark.parametrize(
    "flags",
    [
        {"reflex_modes": ["manual_hold", "auto_eat"]},
        {"reflex_modes": ["auto_eat"], "manual_hold": True},
    ],
)
async def test_manual_stop_survives_cruise_and_milestones_but_idle_does_not_hold(flags) -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        return {"ok": True, "accepted": True}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(solo(**flags))
        assert "manual_hold" in p.snapshot.reflex_modes
        p.brain.on_milestone("mc_health_alert", {"health": 5})
        await p.brain.step_once("milestone_event")
        await p.brain.step_once("cruise")
        assert not calls
        p.ingest_rpc_snapshot({"manual_hold": False})
        assert p.snapshot.reflex_modes == ["auto_eat"]
        for source, player, expected in (("cruise", "", "idle"), ("player_chat", "Friend", "stop")):
            await p.brain._apply_decision(
                McBrainDecision(action="stay"),
                snap=p.snapshot,
                trigger=source,
                speaking_player=player,
                input_summary="stay",
            )
            assert calls[-1]["action_type"] == expected
    finally:
        await p.close()


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "goto"),
        ({"health": 9}, "explore"),
        ({"nearby_entities": ["creeper(4m)"]}, "explore"),
        ({"reflex_modes": ["hazard_water"]}, None),
    ],
)
async def test_segmented_crossing_keeps_route_only_when_safe(changes, expected) -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        return {"ok": True, "snapshot": {"in_water": False, "pos": [76, 64, 42]}}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(solo(pos=[38, 64, 21], in_water=True, **changes))
        target = (220, 64, 120)
        p.brain._goto_relay = {"dimension": "overworld", "target": target, "auto_continue": True}
        await p.brain.step_once("cruise")
        assert [c["action_type"] for c in calls] == ([expected] if expected else [])
        if expected == "goto":
            assert 38 < calls[0]["x"] < 220
            assert p.brain._goto_relay["target"] == target
    finally:
        await p.close()


async def test_water_exit_yields_to_low_oxygen_reflex_then_attempts_shore() -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        return {"ok": True, "snapshot": {"in_water": False, "pos": [5, 64, 0]}}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(solo(in_water=True, reflex_modes=["hazard_water"]))
        await p.brain.step_once("cruise")
        assert not calls
        p.apply_snapshot(solo(in_water=True, free_slots=1))
        await p.brain.step_once("cruise")
        assert [c["action_type"] for c in calls] == ["explore"]
        assert not p.snapshot.in_water
    finally:
        await p.close()


async def test_no_endless_wait_for_an_eat_or_heal_that_never_happens() -> None:
    p = make_unit_mc_plugin()
    try:
        for food, timeout in ((15, 12.0), (20, 30.0)):
            p.apply_snapshot(
                solo(health=2, food=food, inventory_counts={"bread": 1}, safe_food_count=1)
            )
            assert await p.brain._try_survival_task(snap=p.snapshot, now=100.0)
            assert not await p.brain._try_survival_task(snap=p.snapshot, now=101.0 + timeout)
        p.apply_snapshot(
            solo(
                health=2, food=14, inventory_counts={"bread": 1}, safe_food_count=1, reflex_modes=[]
            )
        )
        assert not await p.brain._try_survival_task(snap=p.snapshot, now=300.0)
    finally:
        await p.close()


async def test_unverified_partial_or_held_stack_is_not_new_inventory() -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        if len(calls) < 3:
            return {
                "ok": False,
                "partial": True,
                "outcome": "progressed",
                "steps_completed": ["gather:oak_logx1"],
                "snapshot": {"inventory_counts": {}},
            }
        return {
            "ok": True,
            "outcome": "completed",
            "snapshot": {"inventory_counts": {"bread": 1}, "equipment": {"main_hand": "bread"}},
        }

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(solo())
        for _ in range(2):
            await p.brain.step_once("cruise")
            assert p.brain._objective.outcome == "blocked"
        assert p.brain._objective.blocked("acquire:crafting_table", p.snapshot, p.clock())
        await p.brain._apply_decision(
            McBrainDecision(action="acquire", item_name="bread", count=2),
            snap=p.snapshot,
            trigger="cruise",
            speaking_player="",
            input_summary="bread",
        )
        assert p.brain.recent_turns[-1]["outcome"] == "acquire:unverified"
    finally:
        await p.close()


async def test_failed_foraging_in_different_cells_replans_and_reacts_to_new_food() -> None:
    now = [1000.0]
    calls = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        if params["action_type"] == "explore":
            return {
                "ok": True,
                "outcome": "completed",
                "moved_blocks": 7,
                "snapshot": {"pos": [7 * (len(calls) - 2), 64, 0]},
            }
        return {"ok": False, "accepted": True, "outcome": "blocked", "reason": "block_not_found"}

    p = make_unit_mc_plugin(bridge=bridge, clock=lambda: now[0])
    try:
        p.apply_snapshot(solo(health=0.2, food=15))
        for _ in range(4):
            await p.brain.step_once("cruise")
            now[0] += 7
        assert not await p.brain._try_survival_task(snap=p.snapshot, now=now[0])
        assert p.brain._objective.food_walks == 2
        assert [a["action_type"] for a in calls] == ["acquire", "acquire", "explore", "explore"]
        p.apply_snapshot(solo(health=0.2, food=15, pos=[14, 64, 0], nearby_resources=["carrots"]))
        await p.brain.step_once("cruise")
        assert calls[-1]["action_type"] == "farm" and calls[-1]["crop"] == "carrots"
        assert calls[-1]["mode"] == "harvest"
    finally:
        await p.close()


def reserve_camp(p: Any, **stock: int) -> dict[str, int]:
    items = {"bread": 3, "stone_pickaxe": 1, "stone_sword": 1, "torch": 4, **stock}
    p.apply_snapshot(solo(inventory_counts=items, safe_food_count=items["bread"]))
    p.brain._objective.anchor = (0, 64, 0)
    for name in ("workbench", "furnace", "chest"):
        p.brain.record_waypoint(name, [2, 64, 1], dimension="overworld")
    return items


async def test_unripe_field_waits_after_one_scan_but_new_food_or_hunger_can_interrupt() -> None:
    now = [1000.0]
    calls = []

    async def bridge(_verb, params):
        calls.append(params)
        return {"ok": False, "outcome": "blocked", "reason": "no_ripe_crops"}

    p = make_unit_mc_plugin(bridge=bridge, clock=lambda: now[0])
    try:
        reserve_camp(p)
        p.brain.record_waypoint("farm", [2, 63, 0], dimension="overworld")
        p.ingest_rpc_snapshot({"snapshot": {"nearby_resources": ["wheat"]}})
        assert await p.brain._try_survival_task(snap=p.snapshot, now=now[0])
        now[0] += 6
        assert not await p.brain._try_survival_task(snap=p.snapshot, now=now[0])
        assert len(calls) == 1 and calls[0]["crop"] == "wheat"
        task = p.brain._objective
        key = "farm:harvest:wheat"
        assert task.summary(p.snapshot, now[0])["avoid_here"] == [key]
        assert task.stalled[0].failures == 1
        assert not task.blocked("farm:harvest:carrots", p.snapshot, now[0])
        for change in ({"food": 9}, {"safe_food_count": 0}, {"pos": (21, 64, 0)}):
            assert not task.blocked(key, p.snapshot.model_copy(update=change), now[0])
        now[0] += 300
        assert await p.brain._try_survival_task(snap=p.snapshot, now=now[0])
        assert len(calls) == 2
    finally:
        await p.close()


async def test_partial_reserve_walks_stop_across_cells_and_new_food_still_wins() -> None:
    now = [1000.0]
    calls = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        if params["action_type"] == "explore":
            return {
                "ok": True,
                "outcome": "completed",
                "moved_blocks": 20,
                "snapshot": {"pos": [len(calls) * 20, 64, 0]},
            }
        return {"ok": False, "outcome": "blocked", "reason": "no_ripe_crops"}

    p = make_unit_mc_plugin(bridge=bridge, clock=lambda: now[0])
    try:
        items = reserve_camp(p)
        br = p.brain
        for _ in range(2):
            assert await br._try_survival_task(snap=p.snapshot, now=now[0])
            now[0] += 7
        assert not await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert [call["action_type"] for call in calls] == ["explore", "explore"]
        assert all(call["walk_only"] and call["timeout_ms"] == 12000 for call in calls)
        assert br._objective.food_walks == 2 and br._objective.phase == "food"
        assert SurvivalObjective.restore(br._objective.model_dump(), now[0]).food_walks == 2
        assert SurvivalObjective.restore(br._objective.model_dump(), now[0] + 91).food_walks == 0
        p.ingest_rpc_snapshot({"snapshot": {"in_water": True}})
        assert await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert calls[-1] == {"action_type": "explore", "walk_only": True, "timeout_ms": 12000}
        assert br._objective.phase == "safe" and br._objective.outcome == "blocked"
        p.ingest_rpc_snapshot({"snapshot": {"in_water": False, "nearby_resources": ["carrots"]}})
        assert await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert calls[-1]["action_type"] == "farm" and calls[-1]["crop"] == "carrots"
        p.ingest_rpc_snapshot(
            {"snapshot": {"safe_food_count": 4, "inventory_counts": {**items, "bread": 4}}}
        )
        await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert br._objective.food_walks == 0
    finally:
        await p.close()


async def test_partial_reserve_prefers_nearest_known_farm_to_sowing_or_roaming() -> None:
    p = make_unit_mc_plugin()
    try:
        reserve_camp(p, wheat_seeds=15, stone_hoe=1)
        br = p.brain
        br.record_waypoint("farm", [200, 64, 0], dimension="overworld")
        br.record_waypoint("farm_outpost", [24, 64, 0], dimension="overworld")
        steps = list(br._survival_steps(p.snapshot, urgent=False))
        assert steps[0].decision.action == "goto" and steps[0].decision.x == 24
        assert all(step.decision.mode != "auto" for step in steps)
        p.ingest_rpc_snapshot({"snapshot": {"pos": [24, 64, 0]}})
        assert next(br._survival_steps(p.snapshot, urgent=False)).decision.mode == "auto"
        p.ingest_rpc_snapshot({"snapshot": {"sky_exposed": False}})
        assert all(
            s.decision.mode != "auto" for s in br._task_steps_for_food(p.snapshot, urgent=False)
        )
    finally:
        await p.close()


@pytest.mark.parametrize("consumed", [True, False])
async def test_wheat_plot_requires_seed_consumption_and_preserves_home_farm(consumed: bool) -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append(params)
        return {
            "ok": True,
            "outcome": "completed",
            "planted_count": 3,
            "tilled_count": 3,
            "farm_pos": [10, 63, 0],
            "snapshot": {
                "pos": [9, 64, 0],
                "inventory_counts": {**items, "wheat_seeds": 12 if consumed else 15},
                "nearby_resources": ["wheat"] if consumed else [],
            },
        }

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        items = reserve_camp(p, wheat_seeds=15, stone_hoe=1)
        br = p.brain
        br.record_waypoint("farm", [200, 64, 0], dimension="overworld")
        assert await br._try_survival_task(snap=p.snapshot, now=p.clock())
        assert calls == [
            {
                "action_type": "farm",
                "mode": "auto",
                "crop": "wheat",
                "count": 3,
                "radius": 16,
                "walk_only": True,
            }
        ]
        assert br._camp_pos("farm") == (200, 64, 0)
        if consumed:
            assert br._objective.outcome == "completed"
            assert br._camp_pos("farm_outpost") == (10, 63, 0)
            for step in br._survival_steps(p.snapshot, urgent=False):
                assert step.decision.action != "explore" and step.decision.mode != "auto"
        else:
            assert br._objective.outcome == "blocked"
            assert br._camp_pos("farm_outpost") is None
    finally:
        await p.close()


async def test_pending_smelt_refuels_first_and_distant_batch_does_not_freeze_camp() -> None:
    pending = {"pos": [2, 64, 0], "item_name": "raw_iron", "count": 3}
    calls = []

    async def bridge(_verb: str, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(params)
        if params["action_type"] == "acquire":
            return {
                "ok": True,
                "outcome": "completed",
                "snapshot": {"inventory_counts": {"oak_planks": 4}, "pending_smelt": pending},
            }
        return {
            "ok": True,
            "outcome": "completed",
            "smelted_count": 3,
            "snapshot": {"inventory_counts": {"iron_ingot": 3}, "pending_smelt": None},
        }

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(
            solo(
                pos=[0, 64, 0],
                pending_smelt={**pending, "needs_fuel": True},
                nearby_resources=["oak_log"],
            )
        )
        await p.brain.step_once("cruise")
        await p.brain.step_once("cruise")
        assert calls == [
            {"action_type": "acquire", "item_name": "oak_planks", "count": 2},
            {"action_type": "smelt", "item_name": "raw_iron", "count": 3, "resume_only": True},
        ]
        p.apply_snapshot(solo(pos=[0, 64, 0], pending_smelt={**pending, "pos": [700, 64, 1]}))
        await p.brain.step_once("cruise")
        assert calls[-1].get("item_name") == "crafting_table"
    finally:
        await p.close()


def test_malformed_optional_telemetry_does_not_block_legacy_snapshots() -> None:
    from hakimi_plugin_sdk.mc_common import MinecraftSnapshot

    valid = {"item_name": "raw_iron", "pos": [1, 64, 3], "count": 3}
    for field, bad in (
        ("count", True),
        ("count", 17),
        ("pos", [0, 900, 0]),
        ("pos", [None, 2, 3]),
        ("item_name", ["chat"]),
        ("item_name", "../../bad"),
    ):
        assert MinecraftSnapshot(pending_smelt={**valid, field: bad}).pending_smelt is None
    for counts in (
        {"iron_ingot": True},
        {"bread": -1},
        {"x": 2305},
        {f"item_{i}": 1 for i in range(37)},
    ):
        assert MinecraftSnapshot(inventory_counts=counts).inventory_counts is None
    assert MinecraftSnapshot(inventory_counts={}).inventory_counts == {}


async def test_model_task_interrupted_then_restored_as_a_hint_only() -> None:
    kv: dict[str, Any] = {}

    async def bridge(_verb: str, _params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "accepted": True,
            "reason": "interrupted_by_threat",
            "outcome": "interrupted",
            "threat_mob": "zombie",
        }

    p = make_unit_mc_plugin(kv_store=kv, bridge=bridge)
    try:
        p.apply_snapshot(solo())
        await p.brain._apply_decision(
            McBrainDecision(
                action="acquire", item_name="diamond", count=2, next_goal="never_persist_plan_text"
            ),
            snap=p.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="never_persist_input",
        )
        assert p.brain._objective.suspended == "acquire:diamond"
        assert await p.brain.save_progression_state()
        assert "never_persist" not in str(kv)
    finally:
        await p.close()
    calls = []

    async def after(_verb: str, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(params)
        return {"ok": True, "snapshot": {"inventory_counts": {"crafting_table": 1}}}

    q = make_unit_mc_plugin(kv_store=kv, bridge=after)
    try:
        await q.brain.load_waypoints()
        q.apply_snapshot(solo())
        assert q.brain.telemetry()["survival_task"]["suspended"] == "acquire:diamond"
        await q.brain.step_once("cruise")
        assert [c.get("item_name") for c in calls] == ["crafting_table"]
        assert q.brain._objective.suspended == "acquire:diamond"
    finally:
        await q.close()


@pytest.mark.parametrize(
    ("end", "sky", "state", "expected"),
    [
        (68, False, "completed", "blocked"),
        (69, False, "completed", "progressed"),
        (68, True, "completed", "completed"),
        (68, False, "progressed", "blocked"),
        (69, False, "interrupted", "interrupted"),
    ],
)
def test_stairs_surface_claim_requires_consistent_snapshot(
    end: int, sky: bool, state: str, expected: str
) -> None:
    receipt = normalize_goal_receipt(
        {"action_type": "mine", "mode": "staircase", "target_y": 80},
        {
            "ok": state == "completed",
            "outcome": state,
            "direction": "up",
            "steps_completed": 3,
            "current_y": 71,
            "reached_surface": True,
            "reached_target_y": True,
            "summary": "已回到地表",
            "snapshot": {"pos": [0, end, 0], "sky_exposed": sky},
        },
        (0, 68, 0),
    )
    assert receipt["outcome"] == expected
    assert receipt["ok"] is (expected == "completed")
    if not sky and state != "interrupted":
        assert receipt["reached_surface"] is False
        assert receipt["reached_target_y"] is False
        assert "已回到地表" not in receipt["summary"]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"nearby_entities": ["zombie(11m)"]}, "evade"),
        ({"nearby_entities": ["creeper(13m)"]}, "evade"),
        ({"nearby_entities": ["creeper(14m)"]}, "gather"),
        ({"nearby_entities": ["creeper(14m)"], "inventory_counts": {"dirt": 1}}, "shelter"),
        (
            {"time_of_day": "day", "health": 0.2, "food": 15, "nearby_entities": ["zombie(11m)"]},
            "evade",
        ),
        ({"nearby_entities": ["zombie(11m,blocked)"]}, "gather"),
        ({"nearby_entities": ["enderman(neutral)"]}, "gather"),
        ({"inventory_counts": {"oak_log": 1}}, "craft"),
    ],
)
async def test_empty_night_threats_take_priority_over_digging(
    options: dict[str, Any], expected: str
) -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(params)
        return {"ok": False, "reason": "blocked"}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(solo(**{"time_of_day": "night", **options}))
        await p.brain.step_once("cruise")
        assert calls[0]["action_type"] == expected
        if expected == "craft":
            assert calls[0]["item_name"] == "oak_planks"
    finally:
        await p.close()


async def test_empty_night_changes_location_after_both_dirt_sources_fail() -> None:
    calls = []

    async def bridge(_verb: str, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(params)
        return {"ok": False, "reason": "no_exposed_target"}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(solo(time_of_day="night"))
        for _ in range(5):
            await p.brain.step_once("cruise")
        assert [c.get("block_type", c["action_type"]) for c in calls] == [
            "grass_block",
            "grass_block",
            "dirt",
            "dirt",
            "explore",
        ]
        assert all(c["max_distance"] == 4 for c in calls[:4])
    finally:
        await p.close()


async def test_shallow_overhang_returns_iron_to_camp_while_deep_cave_stays_idle() -> None:
    p = make_unit_mc_plugin()
    try:
        items = reserve_camp(p, bread=4, raw_iron=8)
        overhang = solo(
            pos=[-8.5, 63.0, 0.5],
            sky_exposed=False,
            sky_light=12,
            inventory_counts=items,
            safe_food_count=4,
        )
        p.apply_snapshot(overhang)
        steps = list(p.brain._survival_steps(p.snapshot, urgent=False))
        assert steps[0].phase == "iron"
        assert steps[0].decision.action == "goto"
        assert (steps[0].decision.x, steps[0].decision.y, steps[0].decision.z) == (0.0, 64.0, 0.0)
        assert steps[1].decision.action == "acquire"
        assert steps[1].decision.item_name == "iron_pickaxe"

        for blocked_override in (
            {"sky_light": 2},
            {"pos": [-8.5, 40.0, 0.5]},
            {"cave_entry_pos": [0.0, 70.0, 0.0]},
        ):
            p.apply_snapshot({**overhang, **blocked_override})
            assert list(p.brain._survival_steps(p.snapshot, urgent=False)) == []

        p.apply_snapshot(overhang)
        p.brain._active_plan = "继续探矿"
        assert list(p.brain._survival_steps(p.snapshot, urgent=False)) == []
    finally:
        await p.close()


async def test_cave_exit_starving_crafts_in_bag_rations_before_falling_back_to_exit() -> None:
    calls: list[dict[str, Any]] = []

    async def bridge(_verb: str, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        calls.append(params)
        return {"ok": False, "outcome": "blocked", "reason": "no_crafting_table"}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(
            cave_snapshot(
                food=7,
                safe_food_count=0,
                inventory_counts={"wheat": 3, "cobblestone": 64},
            )
        )
        for _ in range(3):
            await p.brain.step_once("cruise")
        assert [c["action_type"] for c in calls] == ["acquire", "acquire", "goto"]
        assert calls[0]["item_name"] == "bread"
        assert calls[1]["item_name"] == "bread"
        assert calls[2]["walk_only"] is True
        assert [calls[2][k] for k in ("x", "y", "z")] == [10.0, 60.0, 2.0]

        p.apply_snapshot(
            cave_snapshot(
                food=7,
                safe_food_count=0,
                inventory_counts={"beef": 2, "furnace": 1, "cobblestone": 64},
            )
        )
        cook_step = next(p.brain._survival_steps(p.snapshot, urgent=True))
        assert cook_step.cave_exit is False
        assert cook_step.decision.action == "acquire"
        assert cook_step.decision.item_name == "cooked_beef"
    finally:
        await p.close()


async def test_underground_workbench_enables_cave_exit_and_mining_pick_craft() -> None:
    p = make_unit_mc_plugin()
    try:
        bag = {"oak_planks": 2, "cobblestone": 3}
        p.apply_snapshot(cave_snapshot(inventory_counts=bag, nearby_resources=[]))
        p.brain._update_cave_exit(p.snapshot)
        assert p.brain._objective.cave is not None
        assert p.brain._objective.cave.can_craft is False
        descent = McBrainDecision(action="mine", mode="staircase", target_y=10, count=6)
        assert p.brain._prepare_mining(p.snapshot, descent).action == "stay"

        p.apply_snapshot(cave_snapshot(inventory_counts=bag, nearby_resources=["crafting_table"]))
        p.brain._update_cave_exit(p.snapshot)
        assert p.brain._objective.cave is not None
        assert p.brain._objective.cave.can_craft is True
        prep = p.brain._prepare_mining(p.snapshot, descent)
        assert prep.action == "acquire" and prep.item_name == "stone_pickaxe"
    finally:
        await p.close()
