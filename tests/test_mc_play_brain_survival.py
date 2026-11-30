"""Tests for survival alerts, evade feedback, autonomy escalation, death loops, and interrupts."""

from __future__ import annotations

from typing import Any

import pytest

from plugins.minecraft.play_brain import McBrainConfig, McBrainDecision
from tests.helpers.mc_play_brain import (
    allow_budget,
    connected_snapshot,
    make_cruise_gate_response,
    make_decision_json,
    make_unit_mc_plugin,
)


async def test_mc_evade_alerts_and_low_food_stay_zero_token_without_resetting_cruise_timer() -> (
    None
):
    """0-Token survival alerts in evade mode skip Layer 2 and never reset _last_decision_at."""
    clock_now = [3_000_000.0]
    dispatched: list[dict[str, Any]] = []
    screen_calls = 0
    gen_calls = 0

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        return {"ok": True, "accepted": True}

    async def fake_screen(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal screen_calls
        screen_calls += 1
        return {"passed": True}

    async def fake_generate(*_a: Any, **_kw: Any) -> str:
        nonlocal gen_calls
        gen_calls += 1
        return "{}"

    plugin = make_unit_mc_plugin(
        clock=lambda: clock_now[0],
        brain_config=McBrainConfig(event_cooldown_seconds=0.01),
        bridge=fake_bridge,
        screen=fake_screen,
        generate=fake_generate,
    )
    plugin.apply_snapshot(
        connected_snapshot(combat_mode="evade", nearby_players=[], inventory_summary=["dirt:4"])
    )

    try:
        initial_decision_at = plugin.brain._last_decision_at

        # Advance virtual time by 60s and fire mc_low_food, mc_health_alert, mc_death
        clock_now[0] += 60.0
        plugin.brain.on_milestone(
            "mc_low_food", {"food": 20.0, "health": 20.0, "safe_food_count": 0}
        )
        await plugin.brain._execute_cycle("milestone_event")
        assert plugin.brain._last_decision_at == initial_decision_at
        assert screen_calls == 0
        assert gen_calls == 0

        clock_now[0] += 20.0
        plugin.brain.on_milestone("mc_health_alert", {"health": 4.0, "dimension": "overworld"})
        await plugin.brain._execute_cycle("milestone_event")
        assert plugin.brain._last_decision_at == initial_decision_at
        assert screen_calls == 0
        assert gen_calls == 0
        assert {"action_type": "evade"} in dispatched

        clock_now[0] += 10.0
        plugin.brain.on_milestone("mc_death", {"dimension": "overworld", "pos": [1.0, 70.0, 2.0]})
        await plugin.brain._execute_cycle("milestone_event")
        assert plugin.brain._last_decision_at == initial_decision_at
        assert screen_calls == 0
        assert gen_calls == 0
        assert plugin.brain._waypoints["last_death"]["pos"] == [1, 70, 2]
    finally:
        await plugin.close()


async def test_mc_play_brain_evade_feedback_and_bounded_recovery_cadence() -> None:
    """Verify repeated evade surfaces guidance and failed actions use bounded 30s recovery."""
    now = [1000.0]
    decisions: list[dict[str, Any]] = [
        {"action": "explore", "reason": "找树砍木头"},
        {"action": "explore", "reason": "换方向再找树"},
        {"action": "explore", "reason": "第三次尝试找树"},
        {"action": "evade", "reason": "躲怪"},
        {"action": "evade", "reason": "继续躲怪"},
    ]

    async def fake_bridge(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method == "mc.dispatch_goal":
            act = (params or {}).get("action_type")
            if act == "explore":
                return {"ok": False, "accepted": True, "reason": "path_stuck"}
            if act == "evade":
                return {
                    "ok": True,
                    "accepted": True,
                    "combat_mode": "evade",
                    "already_evading": True,
                    "threats_nearby": False,
                }
        return {"ok": True, "accepted": True}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return make_cruise_gate_response(
            should_replan=True,
            stance="gather",
            replan_type="binary",
            template=None,
        )

    async def fake_generate(_scene: str, _payload: dict[str, Any], **_kw: Any) -> str:
        item = decisions.pop(0)
        return make_decision_json(
            item["action"],
            reason=item["reason"],
            next_goal="砍树做木镐",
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
    plugin.apply_snapshot(connected_snapshot(combat_mode="evade", time_of_day="day"))

    try:
        # 1st & 2nd failures schedule bounded 30s recovery; 3rd consecutive failure backs off.
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 1
        assert plugin.brain._recovery_retry_pending is True

        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 2
        assert plugin.brain._recovery_retry_pending is True

        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 3
        assert plugin.brain._recovery_retry_pending is False

        # First redundant evade records already_active_no_threat; second surfaces break-out hint.
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain.recent_turns[-1]["outcome"] == "evade:already_active_no_threat"

        await plugin.brain._execute_cycle("cruise")
        assert (
            plugin.brain.recent_turns[-1]["outcome"] == "evade:already_active_try_shelter_or_gather"
        )
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_model_autonomy_state_facts_action_delta_and_gate_delegation() -> None:
    """Verify state facts, since_last_turn delta, and Layer 1 escalation when idle/stuck."""
    now = [2_000.0]
    seen_payloads: list[dict[str, Any]] = []

    async def fake_bridge(_action: str, _params: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "accepted": True}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        # Layer 1 always tries to keep_current
        return make_cruise_gate_response(
            should_replan=False,
            stance="keep_current",
            replan_type="binary",
            template=None,
        )

    async def fake_generate(_scene: str, payload: dict[str, Any], **_kw: Any) -> str:
        seen_payloads.append(payload)
        return make_decision_json("explore", reason="先上岸觅食", next_goal="找动物或麦子")

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )

    try:
        # 1. Low HP + food=17 (can_natural_regen=False) + 0 safe food -> Layer 1 MUST escalate
        plugin.apply_snapshot(
            connected_snapshot(
                health=3.3,
                food=17.0,
                safe_food_count=0,
                in_water=True,
                pos=(18.5, 62.7, 40.6),
                inventory_summary=["rotten_flesh:7"],
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert len(seen_payloads) == 1
        st1 = seen_payloads[0]["state"]
        assert st1["can_natural_regen"] is False
        assert st1["safe_food_count"] == 0
        assert st1["in_water"] is True
        assert seen_payloads[0]["routing_hint"]["hint"] == "in_water_needs_land"

        # 2. Next turn 60s later with unchanged HP surfaces since_last_turn delta
        now[0] += 60.0
        plugin.apply_snapshot(
            connected_snapshot(
                health=3.3,
                food=17.0,
                safe_food_count=0,
                in_water=False,
                pos=(18.5, 64.0, 40.6),
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert len(seen_payloads) == 2
        st2 = seen_payloads[1]["state"]
        assert "since_last_turn" in st2
        assert "hp:3.3->3.3(unchanged)" in st2["since_last_turn"]
        assert seen_payloads[1]["routing_hint"]["hint"] == "low_hp_cannot_regen_no_food"

        # 3. When sheltered, Layer 1 keep_current still skips Layer 2 (0 main-model tokens)
        plugin.apply_snapshot(
            connected_snapshot(
                health=3.3,
                food=17.0,
                safe_food_count=0,
                in_water=False,
                reflex_modes=["sheltered"],
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert len(seen_payloads) == 2
        assert plugin.brain.cruise_skipped_count == 1
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_low_confidence_solo_progression_and_repeated_death_escalation() -> None:
    """Break solo low-confidence skip loops and escalate repeated rapid deaths with cooldown."""
    now = [5_000.0]
    gen_payloads: list[dict[str, Any]] = []

    async def fake_bridge(_action: str, _params: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "accepted": True}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        # Low-confidence uncertain cruise gate response
        return make_cruise_gate_response(
            should_replan=False,
            stance="keep_current",
            replan_noul=0.45,
            replan_confidence=0.52,
            replan_confident=False,
            stance_confidence=0.42,
            stance_confident=False,
            template=None,
        )

    async def fake_generate(_scene: str, payload: dict[str, Any], **_kw: Any) -> str:
        gen_payloads.append(payload)
        return make_decision_json(
            "acquire",
            item_name="wooden_pickaxe",
            count=1,
            reason="空手先做木镐开荒",
            next_goal="挖石头做石镐",
        )

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(event_cooldown_seconds=0.01),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )

    try:
        # 1. Solo barehanded bot: first 3 low-confidence skips stay 0-Token; 4th escalates!
        plugin.apply_snapshot(
            connected_snapshot(
                health=20.0,
                food=20.0,
                nearby_players=[],
                inventory_summary=["dirt:20", "stick:4"],
            )
        )
        await plugin.brain._execute_cycle("cruise")
        await plugin.brain._execute_cycle("cruise")
        await plugin.brain._execute_cycle("cruise")
        assert len(gen_payloads) == 0
        assert plugin.brain.cruise_skipped_count == 3
        assert plugin.brain._last_reason == "cruise_gate:low_confidence_conservative"

        await plugin.brain._execute_cycle("cruise")
        assert len(gen_payloads) == 1
        assert gen_payloads[-1]["routing_hint"]["hint"] == "solo_progression_after_skips"
        assert plugin.brain._consecutive_cruise_skips == 0

        # 2. Repeated mc_death within 3 min: 1st is 0-Token, 2nd wakes Layer 2, 3rd obeys 90s cap
        plugin.brain.on_milestone("mc_death", {"dimension": "overworld", "pos": [1.0, 71.0, 2.0]})
        await plugin.brain._execute_cycle("milestone_event")
        assert len(gen_payloads) == 1
        assert plugin.brain._last_reason == "fast_milestone:mc_death"

        now[0] += 30.0
        plugin.brain.on_milestone("mc_death", {"dimension": "overworld", "pos": [2.0, 71.0, 3.0]})
        await plugin.brain._execute_cycle("milestone_event")
        assert len(gen_payloads) == 2

        now[0] += 20.0
        plugin.brain.on_milestone("mc_death", {"dimension": "overworld", "pos": [3.0, 71.0, 4.0]})
        await plugin.brain._execute_cycle("milestone_event")
        assert len(gen_payloads) == 2
        assert plugin.brain._last_reason == "fast_milestone:mc_death"
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_threat_interrupt_and_still_in_water_alignment() -> None:
    """Verify interrupted_by_threat/damage avoids 150s penalty backoff and still_in_water flow."""
    now = [9_000.0]
    dispatched: list[dict[str, Any]] = []
    seen_payloads: list[dict[str, Any]] = []
    bridge_queue: list[dict[str, Any]] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        dispatched.append({"action": action, **params})
        if bridge_queue:
            return bridge_queue.pop(0)
        return {"ok": True, "accepted": True}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return make_cruise_gate_response(
            should_replan=False,
            stance="keep_current",
            template=None,
        )

    async def fake_generate(_scene: str, payload: dict[str, Any], **_kw: Any) -> str:
        seen_payloads.append(payload)
        return make_decision_json("evade", reason="遇敌后重新评估先拉开距离")

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            solo_cruise_interval_seconds=105.0,
            evade_cruise_multiplier=2.5,
            threat_interrupt_interval_seconds=12.0,
        ),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )

    try:
        # 1. Segmented goto interrupted by threat: keeps relay with 0 failures/stalls
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(0.0, 64.0, 0.0),
                nearby_players=[],
                sky_exposed=True,
                sky_light=15,
            )
        )
        plugin.brain._first_cruise_pending = False
        bridge_queue.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "interrupted_by_threat",
                "threat_mob": "drowned",
                "interrupted": True,
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=164, y=64, z=0, reason="去远处熔炉"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:interrupted_by_threat(drowned)"
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain._evade_backoff_active is False
        assert plugin.brain._threat_interrupt_pending is True
        assert plugin.brain._goto_relay is not None
        assert plugin.brain._goto_relay["stalls"] == 0
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(12.0)

        # Next cruise escalates even on Layer 1 keep_current with threat_mob context
        bridge_queue.append({"ok": True, "accepted": True, "combat_mode": "evade"})
        await plugin.brain._execute_cycle("cruise")
        assert len(seen_payloads) == 1
        assert seen_payloads[-1]["routing_hint"]["hint"] == "threat_interrupted_reevaluate"
        assert seen_payloads[-1]["routing_hint"]["threat_mob"] == "drowned"

        # 2. interrupted_by_damage while in guard mode + creeper/low HP triggers immediate evade
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(5.0, 64.0, 5.0),
                health=6.0,
                combat_mode="guard",
                nearby_entities=["creeper"],
                nearby_players=[],
            )
        )
        bridge_queue.extend(
            [
                {
                    "ok": False,
                    "accepted": True,
                    "reason": "interrupted_by_damage",
                    "threat_mob": "creeper",
                },
                {"ok": True, "accepted": True, "combat_mode": "evade"},
            ]
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="gather", block_type="oak_log", count=2, reason="砍树"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain.recent_turns[-1]["outcome"] == "gather:interrupted_by_damage(creeper)"
        assert dispatched[-1]["action_type"] == "evade"

        # 3. dispatch_goal exposes threat_mob & interrupted artifacts
        bridge_queue.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "interrupted_by_threat",
                "threat_mob": "drowned",
                "interrupted": True,
            }
        )
        goal_res = await plugin.dispatch_goal({"action_type": "explore"})
        assert goal_res["ok"] is False
        assert goal_res["reason"] == "interrupted_by_threat"
        assert goal_res["artifacts"]["threat_mob"] == "drowned"
        assert goal_res["artifacts"]["interrupted"] is True

        # 4. explore still_in_water records clean outcome, exposes last_dry_pos & routing hint
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(10.0, 64.0, 10.0),
                in_water=False,
                sky_exposed=True,
                sky_light=15,
                nearby_players=[],
            )
        )
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(14.0, 62.0, 14.0),
                in_water=True,
                sky_exposed=True,
                sky_light=15,
                nearby_players=[],
            )
        )
        bridge_queue.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "still_in_water",
                "moved_blocks": 6,
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="explore", reason="游上岸", next_goal="砍树"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "explore:still_in_water"
        assert plugin.brain._chain_next_step is False
        assert plugin.brain._recovery_retry_pending is True
        water_state = plugin.brain._state_payload(plugin.snapshot)
        assert water_state["in_water"] is True
        assert water_state["last_dry_pos"] == [10, 64, 10]

        bridge_queue.append({"ok": True, "accepted": True})
        await plugin.brain._execute_cycle("cruise")
        assert seen_payloads[-1]["routing_hint"]["hint"] == "in_water_needs_land"
        assert seen_payloads[-1]["routing_hint"]["still_in_water"] is True
    finally:
        await plugin.close()
