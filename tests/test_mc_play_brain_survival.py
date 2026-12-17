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
        # A third identical exploration in the same place is suppressed before dispatch.
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 1
        assert plugin.brain._recovery_retry_pending is True

        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 2
        assert plugin.brain._recovery_retry_pending is True

        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 2
        assert plugin.brain._last_reason == "stalled_here:explore"
        assert plugin.brain._recovery_retry_pending is True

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


@pytest.mark.asyncio
async def test_mc_low_food_only_chats_below_16_and_uses_300s_cooldown() -> None:
    """Suppress false hungry chat when food >= 16 and enforce default 300s low-food cooldown."""
    now = [12_000.0]
    chats: list[str] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal" and params.get("action_type") == "chat":
            chats.append(str(params.get("message") or ""))
        return {"ok": True, "accepted": True}

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        bridge=fake_bridge,
    )
    plugin.apply_snapshot(
        connected_snapshot(
            food=20.0,
            nearby_players=["M1haiier"],
            inventory_summary=["dirt:10"],
        )
    )

    try:
        assert plugin.brain.config.low_food_cooldown_seconds == 300.0

        # food=20 and food=16 with safe_food_count=0 MUST NOT send hungry chat!
        plugin.brain.on_milestone(
            "mc_low_food", {"food": 20.0, "health": 20.0, "safe_food_count": 0}
        )
        await plugin.brain._execute_cycle("milestone_event")
        assert chats == []

        now[0] += 15.0
        plugin.brain.on_milestone(
            "mc_low_food", {"food": 16.0, "health": 20.0, "safe_food_count": 0}
        )
        await plugin.brain._execute_cycle("milestone_event")
        assert chats == []

        # Event omitting food falls back to snap.food (still 20.0 -> silent).
        now[0] += 15.0
        plugin.brain.on_milestone("mc_low_food", {"safe_food_count": 0})
        await plugin.brain._execute_cycle("milestone_event")
        assert chats == []

        # food=15.0 (< 16) DOES chat once, then obeys 300s cooldown.
        now[0] += 15.0
        plugin.brain.on_milestone(
            "mc_low_food", {"food": 15.0, "health": 18.0, "safe_food_count": 0}
        )
        await plugin.brain._execute_cycle("milestone_event")
        assert len(chats) == 1
        assert "没吃的" in chats[0]

        now[0] += 120.0
        plugin.brain.on_milestone(
            "mc_low_food", {"food": 12.0, "health": 16.0, "safe_food_count": 0}
        )
        await plugin.brain._execute_cycle("milestone_event")
        assert len(chats) == 1

        # After >= 300s, fallback to snap.food=11.0 allows one reminder.
        now[0] += 190.0
        plugin.apply_snapshot(
            connected_snapshot(
                food=11.0,
                nearby_players=["M1haiier"],
                inventory_summary=["dirt:10"],
            )
        )
        plugin.brain.on_milestone("mc_low_food", {"safe_food_count": 1})
        await plugin.brain._execute_cycle("milestone_event")
        assert len(chats) == 2
        assert "快见底" in chats[1]
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_player_spotted_session_dedupe_and_duplicate_say_suppression() -> None:
    """Swallow repeat mc_player_spotted at 0-Token and suppress duplicate non-chat says."""
    now = [15_000.0]
    dispatched: list[dict[str, Any]] = []
    screen_calls = 0
    gen_calls = 0
    replies: list[str] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        return {"ok": True, "accepted": True}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        nonlocal screen_calls
        screen_calls += 1
        return {"passed": True}

    async def fake_generate(_scene: str, _payload: dict[str, Any], **_kw: Any) -> str:
        nonlocal gen_calls
        gen_calls += 1
        return replies.pop(0)

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            event_cooldown_seconds=0.01,
            chat_debounce_seconds=0.01,
            chat_cooldown_seconds=0.01,
        ),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )
    plugin.apply_snapshot(connected_snapshot(nearby_players=["M1haiier"]))

    try:
        # 1. First mc_player_spotted wakes Layer 2 once and greets M1haiier.
        replies.append(make_decision_json("observe", say="呀，M1haiier你来啦喵~", reason="打招呼"))
        plugin.brain.on_milestone("mc_player_spotted", {"player": "M1haiier"})
        await plugin.brain._execute_cycle("milestone_event")
        assert gen_calls == 1
        assert any(d.get("action_type") == "chat" for d in dispatched)

        # 2. Repeat mc_player_spotted for M1haiier within 1800s is swallowed at 0-Token.
        dispatched.clear()
        now[0] += 60.0
        plugin.brain.on_milestone("mc_player_spotted", {"player": "M1haiier"})
        await plugin.brain._execute_cycle("milestone_event")
        assert gen_calls == 1
        assert screen_calls == 0
        assert dispatched == []
        assert plugin.brain._last_reason == "suppressed:mc_player_spotted"

        # Even if queued directly into _pending_events, _execute_cycle swallows at 0-Token.
        now[0] += 600.0
        plugin.brain._pending_events.append(
            {"event_type": "mc_player_spotted", "player": "M1haiier"}
        )
        await plugin.brain._execute_cycle("milestone_event")
        assert gen_calls == 1
        assert screen_calls == 0

        # 3. A different player (Alice) IS greeted, and chatting suppresses spotted for 600s.
        replies.append(make_decision_json("observe", say="Alice你好呀喵~", reason="打招呼"))
        plugin.brain.on_milestone("mc_player_spotted", {"player": "Alice"})
        await plugin.brain._execute_cycle("milestone_event")
        assert gen_calls == 2

        replies.append(make_decision_json("none", say="在呢Bob喵~", reason="回复聊天"))
        plugin.brain.on_milestone("mc_player_chat", {"player": "Bob", "message": "哈基米在吗"})
        await plugin.brain._execute_cycle("player_chat")
        assert gen_calls == 3

        now[0] += 120.0
        plugin.brain.on_milestone("mc_player_spotted", {"player": "Bob"})
        await plugin.brain._execute_cycle("milestone_event")
        assert gen_calls == 3

        # 4. After > 1800s (or after on_disconnect), M1haiier can be greeted again.
        now[0] += 1900.0
        replies.append(make_decision_json("observe", say="M1haiier又见面啦喵~", reason="再打招呼"))
        plugin.brain.on_milestone("mc_player_spotted", {"player": "M1haiier"})
        await plugin.brain._execute_cycle("milestone_event")
        assert gen_calls == 4

        plugin.brain.on_disconnect()
        assert plugin.brain._player_spotted_at == {}
        assert plugin.brain._player_last_chat_at == {}

        # 5. Non-player_chat duplicate/near-duplicate say within 120s is suppressed; action runs!
        plugin.apply_snapshot(connected_snapshot(nearby_players=["M1haiier"]))
        dispatched.clear()
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="explore",
                say="呀，M1haiier你来啦喵~我正在整理东西呢！",
                reason="巡航打招呼",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert any(d.get("action_type") == "chat" for d in dispatched)
        assert any(d.get("action_type") == "explore" for d in dispatched)

        dispatched.clear()
        now[0] += 30.0
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="observe",
                say="呀，M1haiier你来啦喵！我正在整理东西呢~",
                reason="重复打招呼",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert not any(d.get("action_type") == "chat" for d in dispatched)
        assert dispatched == [{"action_type": "observe"}]
        assert plugin.brain.recent_turns[-1]["say"] == ""

        # player_chat replies are NEVER suppressed even if repeating within 120s.
        dispatched.clear()
        now[0] += 10.0
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="none",
                say="呀，M1haiier你来啦喵~我正在整理东西呢！",
                reason="直接回复玩家",
            ),
            snap=plugin.snapshot,
            speaking_player="M1haiier",
            trigger="player_chat",
            input_summary="M1haiier:你在干嘛",
        )
        assert any(d.get("action_type") == "chat" for d in dispatched)

        # After > 120s, non-player_chat say is allowed again.
        dispatched.clear()
        now[0] += 130.0
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="observe",
                say="呀，M1haiier你来啦喵~我正在整理东西呢！",
                reason="超时后再次说话",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert any(d.get("action_type") == "chat" for d in dispatched)
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_repeated_failure_anti_loop_hint_and_progressive_backoff() -> None:
    """Expose recent_failures to screen/Hydrogen and progressively back off cruise interval."""
    now = [20_000.0]
    screen_payloads: list[dict[str, Any]] = []
    gen_payloads: list[dict[str, Any]] = []
    bridge_queue: list[dict[str, Any]] = [
        {
            "ok": False,
            "accepted": True,
            "reason": "missing_materials",
            "item_name": "white_bed",
            "blocker_item": "white_bed",
        },
        {
            "ok": False,
            "accepted": True,
            "reason": "missing_materials",
            "item_name": "white_bed",
            "blocker_item": "white_bed",
        },
        {
            "ok": False,
            "accepted": True,
            "reason": "missing_materials",
            "item_name": "white_bed",
            "blocker_item": "white_bed",
        },
        {
            "ok": False,
            "accepted": True,
            "reason": "missing_materials",
            "item_name": "white_bed",
            "blocker_item": "white_bed",
        },
        {"ok": True, "accepted": True, "item_name": "white_bed", "acquired_count": 1},
    ]

    async def fake_bridge(_action: str, _params: dict[str, Any]) -> dict[str, Any]:
        return bridge_queue.pop(0)

    async def fake_screen(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        screen_payloads.append(payload)
        return make_cruise_gate_response(
            should_replan=True,
            stance="craft_gear",
            template=None,
        )

    async def fake_generate(_scene: str, payload: dict[str, Any], **_kw: Any) -> str:
        gen_payloads.append(payload)
        return make_decision_json(
            "acquire",
            item_name="white_bed",
            count=1,
            reason="尝试做白床",
            next_goal="睡觉",
        )

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            solo_cruise_interval_seconds=150.0,
            solo_recovery_step_interval_seconds=90.0,
            max_failure_backoff_seconds=420.0,
        ),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )
    plugin.apply_snapshot(connected_snapshot(nearby_players=[], time_of_day="day"))

    try:
        # 1st failure: normal 90s recovery interval, no recent_failures hint yet.
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 1
        assert plugin.brain._same_failure_streak == 1
        assert "recent_failures" not in gen_payloads[-1]
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(90.0)

        # 2nd identical failure: progressive backoff 1.5x (225s) + recent_failures surfaced next.
        now[0] += 90.0
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 2
        assert plugin.brain._same_failure_streak == 2
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(
            225.0
        )

        # solo_progression_after_skips does NOT force-escalate when failure backoff is active.
        plugin.brain._consecutive_cruise_skips = 5
        assert plugin.brain._needs_model_judgment_on_idle(plugin.snapshot) == ""

        # A third proposal at the same site is vetoed even if the model repeats it.
        now[0] += 225.0
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._last_reason == "stalled_here:acquire:white_bed"
        assert len(bridge_queue) == 3
        # Once the cooldown expires the original progressive backoff still applies.
        now[0] += 76.0
        await plugin.brain._execute_cycle("cruise")
        assert screen_payloads[-1]["recent_failures"] == ["acquire:missing_materials:white_bed(x2)"]
        assert gen_payloads[-1]["recent_failures"] == ["acquire:missing_materials:white_bed(x2)"]
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(
            300.0
        )

        # 4th identical failure: backoff 2.5x (375s, capped <= 420s).
        now[0] += 300.0
        await plugin.brain._execute_cycle("cruise")
        assert gen_payloads[-1]["recent_failures"] == ["acquire:missing_materials:white_bed(x3)"]
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(
            375.0
        )

        # Success clears failure streak & acquire:* entries and restores chained cadence.
        now[0] += 375.0
        await plugin.brain._execute_cycle("cruise")
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain._same_failure_streak == 0
        assert plugin.brain._recent_failures_summary(now[0]) == []
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(35.0)
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_wave2_dimension_safety_death_reset_progression_and_rate_isolation() -> None:
    """Verify Nether/End safety, death reset + despawn timer, progression stages, and rate lanes."""
    now = [40_000.0]
    dispatched: list[dict[str, Any]] = []
    screen_calls = 0
    gen_calls = 0

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        return {"ok": True, "accepted": True}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        nonlocal screen_calls
        screen_calls += 1
        return make_cruise_gate_response(should_replan=True, stance="explore", template=None)

    async def fake_generate(_scene: str, _payload: dict[str, Any], **_kw: Any) -> str:
        nonlocal gen_calls
        gen_calls += 1
        return make_decision_json("explore", reason="探索")

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            max_calls_per_10m=1,
            pure_virtual_clock=True,
        ),
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )

    try:
        # 1. Nether & End: sleep blocked locally, _is_night_time False, shelter wakes to exit.
        for raw_dim in ("minecraft:the_nether", "the_end"):
            dispatched.clear()
            plugin.apply_snapshot(
                connected_snapshot(
                    dimension=raw_dim,
                    time_of_day="night",
                    in_shelter=True,
                    reflex_modes=["sheltered"],
                    nearby_players=[],
                )
            )
            assert plugin.brain._is_night_time(plugin.snapshot) is False
            assert (
                plugin.brain._needs_model_judgment_on_idle(plugin.snapshot) == "shelter_exit_needed"
            )
            await plugin.brain._apply_decision(
                McBrainDecision(action="sleep", reason="误尝试在下界睡觉"),
                snap=plugin.snapshot,
                speaking_player="",
                trigger="cruise",
                input_summary="cruise",
            )
            assert dispatched == []
            assert plugin.brain.recent_turns[-1]["outcome"] == "sleep:bed_explodes_in_dimension"

        # 2. Calm no-op retreat_eat (already evade + ready food + no hostiles) keeps backoff off.
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                time_of_day="day",
                combat_mode="evade",
                health=16.0,
                food=12.0,
                inventory_summary=["cooked_beef:8"],
                safe_food_count=8,
                nearby_entities=["cow"],
                nearby_players=[],
            )
        )
        plugin.brain._evade_backoff_active = False
        parsed_retreat = make_cruise_gate_response(
            should_replan=True, stance="retreat_eat", template=None
        )
        from hakimi_plugin_sdk.protocol import parse_screen_decision_result

        outcome, _hint = await plugin.brain._route_cruise_decision(
            parse_screen_decision_result(parsed_retreat),
            snap=plugin.snapshot,
            threat_recheck=False,
        )
        assert outcome == "handled"
        assert plugin.brain._evade_backoff_active is False

        # 3. mc_death clears stale state, sets post_death_recovery, exposes despawn_in_sec,
        # and is_ready() is False while health <= 0 or activity == "等待复活".
        plugin.brain._active_plan = "挖钻石"
        plugin.brain._evade_backoff_active = True
        plugin.brain._consecutive_failures = 3
        plugin.brain._goto_relay = {"target": (100.0, 64.0, 0.0), "dimension": "overworld"}
        plugin.brain.on_milestone(
            "mc_death", {"dimension": "minecraft:overworld", "pos": [25.0, 12.0, -5.0]}
        )
        handled = await plugin.brain._try_fast_survival_milestone(
            event_batch=[{"event_type": "mc_death", "dimension": "overworld"}],
            snap=plugin.snapshot,
            now=now[0],
        )
        assert handled is True
        assert plugin.brain._active_plan == ""
        assert plugin.brain._evade_backoff_active is False
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain._goto_relay is None
        assert plugin.brain._post_death_recovery_pending is True
        st_death = plugin.brain._state_payload(plugin.snapshot)
        death_wps = [w for w in st_death["waypoints"] if w["name"] == "last_death"]
        assert death_wps and 250 <= death_wps[0]["despawn_in_sec"] <= 300

        plugin.apply_snapshot(connected_snapshot(health=0.0, activity="等待复活"))
        assert plugin.brain.is_ready() is False
        plugin.apply_snapshot(connected_snapshot(health=20.0, activity="原地待命"))
        assert plugin.brain.is_ready() is True

        # 3b. 2nd death reported via snapshot updates last_death waypoint (doesn't skip).
        plugin.apply_snapshot(
            connected_snapshot(
                last_death_pos=(99.0, 40.0, -33.0),
                last_death_dimension="minecraft:overworld",
                last_death_at=now[0] + 60.0,
            )
        )
        assert plugin.brain._waypoints["last_death"]["pos"] == [99, 40, -33]

        # 4. Progression stages advance strictly by achieved tier & solo progression never freezes!
        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                inventory_summary=["wooden_pickaxe:1", "cobblestone:12"],
                time_of_day="day",
            )
        )
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "wood"
        plugin.brain._post_death_recovery_pending = False
        plugin.brain._consecutive_cruise_skips = 3
        assert (
            plugin.brain._needs_model_judgment_on_idle(plugin.snapshot)
            == "solo_progression_after_skips"
        )

        # Stone -> iron -> shelter_camp -> diamond -> nether_prep achieved tiers
        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                inventory_summary=["stone_pickaxe:1", "cobblestone:12"],
                time_of_day="day",
            )
        )
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "stone"

        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                inventory_summary=["iron_pickaxe:1", "iron_sword:1"],
                time_of_day="day",
            )
        )
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "iron"

        plugin.brain.record_waypoint("home", (10, 64, -20), dimension="overworld")
        plugin.brain.record_waypoint("chest", (12, 64, -18), dimension="overworld")
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "shelter_camp"

        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                inventory_summary=["iron_pickaxe:1", "diamond:2"],
                time_of_day="day",
            )
        )
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "diamond"

        plugin.apply_snapshot(
            connected_snapshot(
                nearby_players=[],
                inventory_summary=["diamond_pickaxe:1", "obsidian:10"],
                time_of_day="day",
            )
        )
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "nether_prep"

        plugin.apply_snapshot(
            connected_snapshot(
                dimension="the_nether",
                inventory_summary=["diamond_pickaxe:1"],
                equipment={"head": "golden_helmet", "main_hand": "diamond_sword"},
            )
        )
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "nether"

        plugin.apply_snapshot(
            connected_snapshot(
                dimension="the_nether",
                inventory_summary=["diamond_pickaxe:1", "blaze_rod:4"],
                equipment={"head": "golden_helmet", "main_hand": "diamond_sword"},
            )
        )
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "end_prep"

        # Both canonical ender_eye and legacy eye_of_ender normalize to ender_eye -> end_prep.
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                inventory_summary=["ender_eye:4"],
            )
        )
        assert plugin.snapshot.inventory_summary == ["ender_eye:4"]
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "end_prep"

        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                inventory_summary=["eye_of_ender:2"],
            )
        )
        assert plugin.snapshot.inventory_summary == ["ender_eye:2"]
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "end_prep"

        plugin.apply_snapshot(
            connected_snapshot(
                dimension="the_end",
                inventory_summary=["diamond_sword:1"],
            )
        )
        assert plugin.brain._compute_progression_stage(plugin.snapshot) == "end_boss"

        # 5. Cruise quota exhaustion does NOT starve urgent player_chat lane!
        plugin.apply_snapshot(connected_snapshot(nearby_players=["BOISER"], time_of_day="day"))
        plugin.brain._first_cruise_pending = False
        plugin.brain._call_times.clear()
        plugin.brain._urgent_call_times.clear()
        await plugin.brain._execute_cycle("cruise")
        assert len(plugin.brain._call_times) == 1
        assert len(plugin.brain._urgent_call_times) == 0

        # Cruise bucket is now full (1/1), but urgent player_chat still succeeds!
        plugin.brain.on_milestone("mc_player_chat", {"player": "BOISER", "message": "帮我挖点铁"})
        now[0] += 5.0
        trig = await plugin.brain.step_once()
        assert trig == "player_chat"
        assert len(plugin.brain._urgent_call_times) == 1
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_low_food_plugin_gating_no_1meat_churn_and_death_prune() -> None:
    """Verify plugin mc_low_food gating, no 1-meat churn at food>=18, and death cleanup."""
    now = [20_000.0]
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def fake_emit(event_type: str, payload: dict[str, Any], **_kwargs: Any) -> None:
        emitted.append((event_type, dict(payload)))

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        emit_world_event=fake_emit,
        mark_client_connected=True,
    )
    try:
        await plugin.update_snapshot(
            connected_snapshot(
                health=20.0,
                food=19.0,
                safe_food_count=0,
                inventory_summary=["beef:1"],
                nearby_players=[],
            )
        )
        emitted.clear()
        plugin.brain._last_reason = "explore:ok"

        # 1. Well-fed (food=19 >= 16) mc_low_food is suppressed at plugin ingress & brain:
        #    0 DB emissions, no "食物告急", _last_reason untouched.
        await plugin._on_node_event(
            {
                "event": "mc.milestone",
                "payload": {
                    "event_type": "mc_low_food",
                    "payload": {"food": 19.0, "health": 20.0, "safe_food_count": 0},
                },
            }
        )
        assert emitted == []
        assert plugin.brain._pending_events == []
        assert plugin.brain._last_reason == "explore:ok"
        assert "食物告急" not in plugin.brain._session_milestones

        # Even if called directly on _try_fast_survival_milestone with food=19 & beef:1,
        # it does NOT escalate to L2 (1-meat churn guard) and does NOT pollute _last_reason.
        handled_one_meat = await plugin.brain._try_fast_survival_milestone(
            event_batch=[
                {"event_type": "mc_low_food", "food": 19.0, "health": 20.0, "safe_food_count": 0}
            ],
            snap=plugin.snapshot,
            now=now[0],
        )
        assert handled_one_meat is True
        assert plugin.brain._last_reason == "explore:ok"
        assert "食物告急" not in plugin.brain._session_milestones

        # 2. Genuine low food (food=14 < 16) emits once and obeys 300s plugin cooldown.
        await plugin._on_node_event(
            {
                "event": "mc.milestone",
                "payload": {
                    "event_type": "mc_low_food",
                    "payload": {"food": 14.0, "health": 18.0, "safe_food_count": 0},
                },
            }
        )
        assert len([e for e in emitted if e[0] == "mc_low_food"]) == 1

        now[0] += 180.0
        await plugin._on_node_event(
            {
                "event": "mc.milestone",
                "payload": {
                    "event_type": "mc_low_food",
                    "payload": {"food": 13.0, "health": 18.0, "safe_food_count": 0},
                },
            }
        )
        assert len([e for e in emitted if e[0] == "mc_low_food"]) == 1

        now[0] += 130.0
        await plugin._on_node_event(
            {
                "event": "mc.milestone",
                "payload": {
                    "event_type": "mc_low_food",
                    "payload": {"food": 12.0, "health": 18.0, "safe_food_count": 0},
                },
            }
        )
        assert len([e for e in emitted if e[0] == "mc_low_food"]) == 2

        # 3. Death frame (health -> 0) MUST NOT emit spurious mc_health_alert;
        #    reset_on_death() prunes queued pre-death tactical events.
        emitted.clear()
        await plugin.update_snapshot(connected_snapshot(health=10.0, food=14.0))
        await plugin.update_snapshot(connected_snapshot(health=0.0, food=14.0))
        assert [e for e in emitted if e[0] == "mc_health_alert"] == []

        plugin.brain._pending_events = [
            {"event_type": "mc_health_alert", "health": 3.0},
            {"event_type": "mc_low_food", "food": 10.0},
            {"event_type": "mc_rare_find", "block": "diamond_ore"},
        ]
        plugin.brain.reset_on_death()
        assert [ev["event_type"] for ev in plugin.brain._pending_events] == ["mc_rare_find"]
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_phantom_aerial_threat_shelter_recovery_and_explore_anti_wander() -> None:
    """Verify phantom threat, urgent night recovery, explore_streak, and L1 active_plan."""
    from hakimi_plugin_sdk.protocol import parse_screen_decision_result
    from plugins.minecraft.play_brain_models import _is_immediate_hostile, _parse_nearby_entity

    # 1. Overhead phantom is an immediate unblocked threat up to 20m; blocked phantom is safe.
    assert _is_immediate_hostile(_parse_nearby_entity("phantom(16m,up+8)")) is True
    assert _is_immediate_hostile(_parse_nearby_entity("phantom(up+6)")) is True
    assert _is_immediate_hostile(_parse_nearby_entity("phantom(16m,up+8,blocked)")) is False
    assert _is_immediate_hostile(_parse_nearby_entity("phantom(25m,up+8)")) is False

    now = [25_000.0]
    screen_payloads: list[dict[str, Any]] = []
    bridge_queue: list[dict[str, Any]] = []

    async def fake_bridge(_action: str, _params: dict[str, Any]) -> dict[str, Any]:
        return bridge_queue.pop(0) if bridge_queue else {"ok": True, "accepted": True}

    async def fake_screen(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        screen_payloads.append(payload)
        return make_cruise_gate_response(should_replan=False, stance="keep_current", template=None)

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            solo_cruise_interval_seconds=90.0,
            solo_recovery_step_interval_seconds=45.0,
            threat_interrupt_interval_seconds=12.0,
        ),
        bridge=fake_bridge,
        screen=fake_screen,
    )
    try:
        # 2. Night + sky_exposed + overhead phantom:
        #    - _needs_model_judgment_on_idle escalates
        #    - mc_health_alert escalates (never swallowed by 0-Token evade)
        #    - retreat_eat escalates with phantom_overhead_need_shelter_or_roof
        plugin.apply_snapshot(
            connected_snapshot(
                time_of_day="night",
                sky_exposed=True,
                in_shelter=False,
                health=8.0,
                food=16.0,
                combat_mode="evade",
                nearby_players=[],
                nearby_entities=["phantom(14m,up+7)"],
                inventory_summary=["stone_pickaxe:1", "wheat_seeds:6"],
            )
        )
        plugin.brain._first_cruise_pending = False
        assert (
            plugin.brain._needs_model_judgment_on_idle(plugin.snapshot)
            == "night_exposed_need_sleep_or_shelter"
        )
        handled_hp = await plugin.brain._try_fast_survival_milestone(
            event_batch=[{"event_type": "mc_health_alert", "health": 4.0}],
            snap=plugin.snapshot,
            now=now[0],
        )
        assert handled_hp is False

        retreat_screen = parse_screen_decision_result(
            make_cruise_gate_response(should_replan=True, stance="retreat_eat", template=None)
        )
        outcome, hint = await plugin.brain._route_cruise_decision(
            retreat_screen, snap=plugin.snapshot
        )
        assert outcome == "escalate"
        assert hint is not None and hint["hint"] == "phantom_overhead_need_shelter_or_roof"

        # 3. shelter:unsafe_shelter_ground at night -> 12s urgent retry + shelter_recovery_advice
        bridge_queue.append({"ok": False, "accepted": True, "reason": "unsafe_shelter_ground"})
        await plugin.brain._apply_decision(
            McBrainDecision(action="shelter", mode="auto", reason="遇幻翼挖掩体"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._shelter.urgent_shelter_retry_pending is True
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(12.0)
        gen_payload = plugin.brain._build_generate_payload(
            trigger="cruise", snap=plugin.snapshot, chat_batch=[], event_batch=[]
        )
        assert "shelter_recovery_advice" in gen_payload["routing_hint"]
        assert "phantom_advice" in gen_payload["routing_hint"]

        # 4. noop evade on streak=1 under night/phantom also triggers 12s urgent retry (not 90s)
        plugin.brain._shelter.urgent_shelter_retry_pending = False
        bridge_queue.append(
            {
                "ok": True,
                "accepted": True,
                "already_evading": True,
                "threats_nearby": False,
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="evade", reason="尝试躲幻翼"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._evade_noop_streak == 1
        assert plugin.brain._shelter.urgent_shelter_retry_pending is True
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(12.0)

        # 5. Consecutive explore streak triggers explore_loop_advice; non-explore resets it;
        #    active_plan clears when next_goal == "" and passes to L1 screen_if_needed.
        plugin.apply_snapshot(
            connected_snapshot(
                time_of_day="day",
                sky_exposed=True,
                in_shelter=False,
                health=20.0,
                food=19.0,
                nearby_players=[],
                nearby_entities=[],
                inventory_summary=["stone_pickaxe:1", "wheat_seeds:6"],
            )
        )
        for _ in range(2):
            bridge_queue.append({"ok": True, "accepted": True, "moved_blocks": 14})
            await plugin.brain._apply_decision(
                McBrainDecision(action="explore", reason="探索找动物", next_goal="继续找食物"),
                snap=plugin.snapshot,
                speaking_player="",
                trigger="cruise",
                input_summary="cruise",
            )
        assert plugin.brain._nav.consecutive_explore_count == 2
        assert plugin.brain._active_plan == "继续找食物"
        await plugin.brain._screen_if_needed(
            trigger="cruise", snap=plugin.snapshot, chat_batch=[], event_batch=[]
        )
        assert screen_payloads[-1]["active_plan"] == "继续找食物"

        gen_explore = plugin.brain._build_generate_payload(
            trigger="cruise", snap=plugin.snapshot, chat_batch=[], event_batch=[]
        )
        assert gen_explore["state"]["explore_streak"] == 2
        assert "STOP looping explore" in gen_explore["routing_hint"]["explore_loop_advice"]
        assert "farm" in gen_explore["routing_hint"]["explore_loop_advice"]
        assert "staircase" in gen_explore["routing_hint"]["explore_loop_advice"]

        # In Nether, explore_loop_advice MUST NOT suggest Overworld farm, Y=16 iron, or OW camp
        plugin.brain.record_waypoint("home", [0, 64, 0], dimension="overworld")
        nether_snap = plugin.apply_snapshot(
            connected_snapshot(
                dimension="the_nether",
                health=20.0,
                food=19.0,
                nearby_players=[],
                inventory_summary=["stone_pickaxe:1", "wheat_seeds:6"],
            )
        )
        gen_nether_explore = plugin.brain._build_generate_payload(
            trigger="cruise", snap=nether_snap, chat_batch=[], event_batch=[]
        )
        nether_adv = gen_nether_explore["routing_hint"]["explore_loop_advice"]
        assert "farm(mode='auto')" not in nether_adv
        assert "target_y=16" not in nether_adv
        assert "return to camp waypoints" not in nether_adv
        assert "portal" in nether_adv
        plugin.apply_snapshot(
            connected_snapshot(
                time_of_day="day",
                sky_exposed=True,
                in_shelter=False,
                health=20.0,
                food=19.0,
                nearby_players=[],
                nearby_entities=[],
                inventory_summary=["stone_pickaxe:1", "wheat_seeds:6"],
            )
        )

        # Non-explore action with empty next_goal clears stale active_plan & explore_streak
        bridge_queue.append(
            {
                "ok": True,
                "accepted": True,
                "harvested_count": 2,
                "planted_count": 4,
                "farm_pos": [18, 64, -12],
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="farm", mode="auto", reason="种小麦", next_goal=""),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._nav.consecutive_explore_count == 0
        assert plugin.brain._active_plan == ""
        assert plugin.brain._waypoints["farm"]["pos"] == [18, 64, -12]

        # 6. retreat_eat direct evade logs non-empty outcome and tracks noop streak
        plugin.apply_snapshot(
            connected_snapshot(
                time_of_day="day",
                health=10.0,
                food=12.0,
                combat_mode="evade",
                inventory_summary=["cooked_beef:2"],
                safe_food_count=2,
                nearby_entities=["zombie(6m)"],
                nearby_players=[],
            )
        )
        plugin.brain._evade_noop_streak = 0
        bridge_queue.append(
            {"ok": True, "accepted": True, "already_evading": True, "threats_nearby": False}
        )
        out_r, _ = await plugin.brain._route_cruise_decision(retreat_screen, snap=plugin.snapshot)
        assert out_r == "handled"
        assert plugin.brain.recent_turns[-1]["outcome"] == "evade:already_active_no_threat"
        assert plugin.brain._evade_noop_streak == 1
    finally:
        await plugin.close()
