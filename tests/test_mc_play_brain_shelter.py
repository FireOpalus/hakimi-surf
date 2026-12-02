"""Tests for MC shelter actions, cold-start cruise, evade/shelter backoff, and night pit guards."""

from __future__ import annotations

from typing import Any

import pytest

from hakimi.plugin_bus.protocol import _sanitize_payload
from plugins.minecraft.play_brain import (
    MC_PLAY_RESPONSE_SCHEMA,
    McBrainConfig,
    McBrainDecision,
)
from tests.helpers.mc_play_brain import (
    allow_budget,
    connected_snapshot,
    make_cruise_gate_response,
    make_decision_json,
    make_unit_mc_plugin,
    wait_until,
)


async def test_mc_initial_15s_cold_start_wood_shortfall_and_shelter_action() -> None:
    """Verify 15s cold-start cruise, craft need_logs formatting, and mc.shelter dispatch."""
    assert "shelter" in MC_PLAY_RESPONSE_SCHEMA["properties"]["action"]["enum"]
    assert {"auto", "enter", "exit"} <= set(MC_PLAY_RESPONSE_SCHEMA["properties"]["mode"]["enum"])

    clock_now = [4_000_000.0]
    dispatched: list[dict[str, Any]] = []
    screen_count = 0

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
            act = params.get("action_type")
            if act == "craft":
                return {
                    "ok": False,
                    "accepted": True,
                    "reason": "missing_materials",
                    "missing_materials": [{"item": "stick", "need": 1, "have": 0, "shortfall": 1}],
                    "wood_shortfall_planks": 4,
                    "wood_shortfall_logs": 1,
                }
            if act == "shelter":
                return {
                    "ok": True,
                    "accepted": True,
                    "mode": params.get("mode", "enter"),
                    "sheltered": params.get("mode") != "exit",
                    "shelter_pos": [0, 61, 0],
                }
        return {"ok": True, "accepted": True}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        nonlocal screen_count
        screen_count += 1
        return make_cruise_gate_response(
            should_replan=False,
            stance="keep_current",
        )

    plugin = make_unit_mc_plugin(
        clock=lambda: clock_now[0],
        brain_config=McBrainConfig(
            solo_cruise_interval_seconds=150.0,
            initial_cruise_delay_seconds=0.05,
        ),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
    )
    plugin.apply_snapshot(connected_snapshot(nearby_players=[]))

    try:
        # 1. Cold-start fires initial cruise after initial_cruise_delay_seconds (not 150s!)
        plugin.brain.start()
        await wait_until(lambda: screen_count >= 1)
        assert plugin.brain._first_cruise_pending is False

        # 2. Craft wood shortfall includes need_logs:1 hint in outcome
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="craft",
                item_name="wooden_sword",
                count=1,
                reason="做把木剑防身",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "missing:stickx1,need_logs:1"

        # 3. Shelter action dispatches enter & exit cleanly
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="shelter",
                mode="enter",
                reason="夜晚无床先挖掩体苟到天亮",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "shelter", "mode": "enter"}
        assert plugin.brain.recent_turns[-1]["outcome"] == "shelter:entered"
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_action_log_not_truncated_by_plugin_bus_and_evade_shelter_backoff() -> None:
    """Verify plugin_bus keeps 30 action_log entries & status keys, and evade/shelter back off."""
    now = [1000.0]
    decisions: list[dict[str, Any]] = [
        {"action": "evade", "reason": "附近怪物太多先躲开"},
        {"action": "mine", "block_type": "stone", "count": 4, "reason": "安全了继续挖石头"},
    ]

    async def fake_bridge(_method: str, _params: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"ok": True, "accepted": True, "combat_mode": "evade", "fled_to": [10, 10]}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return make_cruise_gate_response(
            should_replan=True,
            stance="gather",
            replan_type="binary",
            template=None,
            include_probabilities=False,
        )

    async def fake_generate(_scene: str, _payload: dict[str, Any], **_kw: Any) -> str:
        item = decisions.pop(0)
        return make_decision_json(
            item["action"],
            block_type=item.get("block_type", ""),
            count=item.get("count", 0),
            reason=item["reason"],
            next_goal="寻找树木和食物",
        )

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            cruise_interval_seconds=45.0,
            solo_cruise_interval_seconds=60.0,
            evade_cruise_multiplier=2.5,
            sheltered_cruise_multiplier=3.0,
            chained_step_interval_seconds=15.0,
            solo_chained_step_interval_seconds=40.0,
            recovery_step_interval_seconds=30.0,
        ),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )

    try:
        # 1. Populate 30 action_log entries; verify _sanitize_payload preserves all 30 & all keys.
        for idx in range(30):
            now[0] = 1000.0 + idx * 10.0
            plugin.brain._append_recent_turn(
                trigger="cruise",
                input_summary="cruise",
                say="",
                action="mine",
                reason=f"step_{idx}",
                outcome="mine:stonex4",
            )
        raw_status = plugin.status_dict()
        sanitized = _sanitize_payload(raw_status, None)
        assert "nearby_entities" in sanitized
        assert "recent_chat_or_sign" in sanitized
        assert "nearby_resources" in sanitized
        assert "planning_fingerprint" in sanitized
        brain_sanitized = sanitized["brain"]
        assert len(brain_sanitized["action_log"]) == 30
        assert brain_sanitized["action_log"][-1]["ts"] == 1290.0
        assert brain_sanitized["action_log"][-1]["reason"] == "step_29"
        assert "brain_screen_blocked_count" in brain_sanitized
        assert "brain_cruise_skipped_count" in brain_sanitized
        assert "brain_layer1_routed_count" in brain_sanitized
        assert brain_sanitized["brain_busy"] is False

        # 2. Normal peaceful state (default combat_mode="evade") keeps standard 60s solo interval.
        plugin.brain._first_cruise_pending = False
        snap_peaceful = connected_snapshot(
            combat_mode="evade",
            nearby_players=[],
            activity="原地待命",
            time_of_day="day",
            reflex_modes=(),
        )
        plugin.apply_snapshot(snap_peaceful)
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(60.0)

        # 3. Choosing action="evade" enables evade backoff (2.5x = 150s solo, 112.5s with players).
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._evade_backoff_active is True
        interval_evade_solo = plugin.brain._compute_cruise_interval(plugin.snapshot, now[0])
        assert interval_evade_solo == pytest.approx(150.0)

        snap_with_player = connected_snapshot(
            combat_mode="evade", nearby_players=("BOISER",), activity="原地待命", time_of_day="day"
        )
        plugin.apply_snapshot(snap_with_player)
        interval_evade_player = plugin.brain._compute_cruise_interval(plugin.snapshot, now[0])
        assert interval_evade_player == pytest.approx(112.5)

        # 4. Choosing a non-evade action ("mine") clears evade backoff and restores chaining.
        plugin.apply_snapshot(snap_peaceful)
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._evade_backoff_active is False
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(40.0)
        plugin.apply_snapshot(snap_with_player)
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(15.0)

        # 5. Layer 0 active evade reflex backs off to 2.5x even when _chain_next_step was set.
        snap_evade_reflex = connected_snapshot(
            combat_mode="evade",
            nearby_players=[],
            activity="躲避怪物",
            time_of_day="day",
            reflex_modes=("auto_eat", "evade_active"),
        )
        plugin.apply_snapshot(snap_evade_reflex)
        interval_reflex = plugin.brain._compute_cruise_interval(plugin.snapshot, now[0])
        assert interval_reflex == pytest.approx(150.0)

        # 6. Sheltered at night backs off to 3.0x (180s) & keeps mc_low_food 0-Token; day resumes.
        snap_shelter_night = connected_snapshot(
            combat_mode="evade",
            nearby_players=[],
            activity="掩体避险",
            time_of_day="night",
            reflex_modes=("sheltered",),
            inventory_summary=["raw_beef:2"],
        )
        plugin.apply_snapshot(snap_shelter_night)
        interval_shelter = plugin.brain._compute_cruise_interval(plugin.snapshot, now[0])
        assert interval_shelter == pytest.approx(180.0)
        handled_fast = await plugin.brain._try_fast_survival_milestone(
            event_batch=[{"event_type": "mc_low_food", "safe_food_count": 0}],
            snap=plugin.snapshot,
            now=now[0],
        )
        assert handled_fast is True

        snap_shelter_day = connected_snapshot(
            combat_mode="evade",
            nearby_players=[],
            activity="掩体避险",
            time_of_day="day",
            reflex_modes=("sheltered",),
        )
        plugin.apply_snapshot(snap_shelter_day)
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(40.0)
        plugin.apply_snapshot(
            connected_snapshot(
                combat_mode="evade",
                nearby_players=["BOISER"],
                activity="掩体避险",
                time_of_day="day",
                reflex_modes=("sheltered",),
            )
        )
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(15.0)

        # 7. _format_acquire_outcome surfaces wood_shortfall_logs so Layer 2 stops looping acquire.
        acq_note = plugin.brain._format_acquire_outcome(
            {
                "ok": False,
                "reason": "no_crafting_table",
                "item_name": "stone_pickaxe",
                "blocker_item": "stone_pickaxe",
                "wood_shortfall_logs": 1,
                "wood_shortfall_planks": 3,
            },
            "stone_pickaxe",
        )
        assert acq_note == "acquire:no_crafting_table:stone_pickaxe,need_logs:1"

        # 8. goto always records non-empty outcome in action_log.
        plugin.apply_snapshot(connected_snapshot(pos=(0.0, 64.0, 0.0)))

        async def goto_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
            if action == "mc.dispatch_goal" and int(params.get("x", 0)) == 20:
                return {
                    "ok": True,
                    "accepted": True,
                    "bridge_ready": True,
                    "partial": True,
                    "moved_blocks": 12,
                    "summary": "向目标推进12格",
                }
            return {"ok": True, "accepted": True, "bridge_ready": True, "summary": "已到达"}

        plugin._call_bridge = goto_bridge  # type: ignore[method-assign]
        now[0] += 1.0
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=10, y=64, z=5, reason="go_home"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.action_log[-1]["outcome"] == "goto:(10,64,5)"

        now[0] += 1.0
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=20, y=64, z=0, reason="go_partial"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.action_log[-1]["outcome"] == "goto:partial(12m)"

        now[0] += 1.0
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=2500, y=64, z=0, reason="too_far"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.action_log[-1]["outcome"] == "goto:distance_exceeded(2500m)"
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_shelter_acquire_bed_guard_and_daytime_resume() -> None:
    """Block acquire bed/3x3 loops while enclosed in night shelter; resume normally in daytime."""
    now = [8_000.0]
    dispatched: list[dict[str, Any]] = []
    screen_calls = 0
    generate_calls = 0
    bridge_reply: dict[str, Any] = {"ok": True, "accepted": True, "acquired_count": 4}

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        dispatched.append({"action": action, **params})
        return dict(bridge_reply)

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        nonlocal screen_calls
        screen_calls += 1
        return make_cruise_gate_response(
            should_replan=True,
            stance="craft_gear",
            template=None,
        )

    async def fake_generate(_scene: str, _payload: dict[str, Any], **_kw: Any) -> str:
        nonlocal generate_calls
        generate_calls += 1
        return make_decision_json("shelter", mode="exit", reason="天亮了挖开掩体出门")

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            solo_cruise_interval_seconds=60.0,
            sheltered_cruise_multiplier=3.0,
        ),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )

    try:
        # 1. Night shelter pit (in_shelter=True): 0-Token hold skips BOTH screen & Layer 2!
        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                in_shelter=True,
                reflex_modes=["sheltered"],
                time_of_day="night",
                activity="掩体避险",
                inventory_summary=["white_wool:3", "oak_planks:2"],
                nearby_entities=["zombie", "creeper"],
            )
        )
        plugin.brain._first_cruise_pending = False
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(
            180.0
        )
        assert plugin.brain._state_payload(plugin.snapshot)["in_shelter"] is True

        await plugin.brain._execute_cycle("cruise")
        assert screen_calls == 0
        assert generate_calls == 0
        assert plugin.brain._last_reason == "cruise_gate:sheltered_night_hold"
        assert dispatched == []

        # 1b. Urgent hazard inside night shelter (flooded pit) still escalates to screen/Layer 2.
        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                in_shelter=True,
                reflex_modes=["sheltered", "hazard_water"],
                in_water=True,
                time_of_day="night",
                activity="掩体避险",
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert screen_calls == 1
        assert generate_calls == 1
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                in_shelter=True,
                reflex_modes=["sheltered"],
                time_of_day="night",
                activity="掩体避险",
                inventory_summary=["white_wool:3", "oak_planks:2"],
            )
        )

        # 2. Direct Layer 2 decisions for acquire bed/3x3 & craft bed are blocked pre-dispatch
        for act, item in (
            ("acquire", "white_bed"),
            ("acquire", "bed"),
            ("acquire", "stone_pickaxe"),
            ("acquire", "crafting_table"),
            ("craft", "white_bed"),
        ):
            await plugin.brain._apply_decision(
                McBrainDecision(action=act, item_name=item, count=1, reason="掩体内尝试合成"),
                snap=plugin.snapshot,
                speaking_player="",
                trigger="cruise",
                input_summary="cruise",
            )
            assert dispatched == []
            assert plugin.brain.recent_turns[-1]["outcome"] == f"{act}:blocked_in_shelter:{item}"
            assert plugin.brain._recovery_retry_pending is False
            assert plugin.brain._chain_next_step is False

        # 3. Safe in-pit 2x2 craft with owned materials (torch) is still permitted
        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                in_shelter=True,
                reflex_modes=["sheltered"],
                time_of_day="night",
                inventory_summary=["coal:2", "stick:4"],
            )
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="acquire", item_name="torch", count=4, reason="插火把照明"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert len(dispatched) == 1
        assert dispatched[-1]["item_name"] == "torch"

        # 4. CN sheltered_no_space receipt formats cleanly without 30s recovery retry loop
        dispatched.clear()
        bridge_reply = {
            "ok": False,
            "accepted": True,
            "reason": "sheltered_no_space",
            "item_name": "white_bed",
            "blocker_item": "crafting_table",
            "wood_shortfall_logs": 2,
        }
        plugin.apply_snapshot(
            connected_snapshot(nearby_players=[], in_shelter=False, time_of_day="night")
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="acquire", item_name="white_bed", count=1, reason="做床"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert (
            plugin.brain.recent_turns[-1]["outcome"]
            == "acquire:sheltered_no_space:crafting_table,need_logs:2"
        )
        assert plugin.brain._recovery_retry_pending is False

        # 5. Daytime in shelter escalates cleanly so bot can exit shelter
        dispatched.clear()
        bridge_reply = {"ok": True, "accepted": True, "mode": "exit", "sheltered": False}
        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                in_shelter=True,
                reflex_modes=["sheltered"],
                time_of_day="day",
                activity="掩体避险",
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert screen_calls == 2
        assert generate_calls == 2
        assert dispatched[-1]["action_type"] == "shelter"
        assert dispatched[-1]["mode"] == "exit"
    finally:
        await plugin.close()
