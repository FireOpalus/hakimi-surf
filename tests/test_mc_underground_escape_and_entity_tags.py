"""Tests for entity spatial tags, evade/retreat_eat anti-stall, and upward staircase escape."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hakimi_plugin_sdk.mc_common import sanitize_snapshot_dict
from hakimi_plugin_sdk.protocol import parse_screen_decision_result
from plugins.minecraft.play_brain import (
    MC_PLAY_TASK_INSTRUCTION,
    McBrainConfig,
    McBrainDecision,
    ParsedNearbyEntity,
    _parse_nearby_entity,
)
from plugins.minecraft.play_brain_models import _is_creeper_guard_blocker, _is_immediate_hostile
from tests.helpers.mc_play_brain import (
    allow_budget,
    connected_snapshot,
    make_cruise_gate_response,
    make_decision_json,
    make_unit_mc_plugin,
)


@pytest.mark.asyncio
async def test_parse_nearby_entity_legacy_and_spatial_tags_and_snapshot_sanitization() -> None:
    """Verify legacy & compact spatial entity parsing, threat classification, and non-truncation."""
    assert _parse_nearby_entity("") == ParsedNearbyEntity(name="")
    assert _parse_nearby_entity(None) == ParsedNearbyEntity(name="")
    assert _parse_nearby_entity("creeper") == ParsedNearbyEntity(name="creeper")
    assert _parse_nearby_entity("minecraft:Creeper") == ParsedNearbyEntity(name="creeper")
    assert _parse_nearby_entity("enderman(neutral)") == ParsedNearbyEntity(
        name="enderman", neutral=True
    )
    assert _parse_nearby_entity("creeper(6m)") == ParsedNearbyEntity(name="creeper", dist_m=6.0)
    assert _parse_nearby_entity("creeper(9m,blocked)") == ParsedNearbyEntity(
        name="creeper", dist_m=9.0, blocked=True
    )
    assert _parse_nearby_entity("creeper(11m,up+3)") == ParsedNearbyEntity(
        name="creeper", dist_m=11.0, dy=3
    )
    assert _parse_nearby_entity("creeper(9m,down-4,blocked)") == ParsedNearbyEntity(
        name="creeper", dist_m=9.0, dy=-4, blocked=True
    )
    assert _parse_nearby_entity("enderman(neutral,8m)") == ParsedNearbyEntity(
        name="enderman", dist_m=8.0, neutral=True
    )

    # Threat classification: immediate unblocked vs distant/blocked vs conservative guard blocker
    legacy_creeper = _parse_nearby_entity("creeper")
    close_creeper = _parse_nearby_entity("creeper(6m)")
    cornered_blocked = _parse_nearby_entity("creeper(4m,blocked)")
    mid_blocked = _parse_nearby_entity("creeper(6m,blocked)")
    far_blocked = _parse_nearby_entity("creeper(9m,blocked)")
    deep_blocked = _parse_nearby_entity("creeper(9m,down-4,blocked)")
    far_unblocked = _parse_nearby_entity("creeper(11m,up+3)")
    neutral_ender = _parse_nearby_entity("enderman(neutral,8m)")
    hostile_ender = _parse_nearby_entity("enderman(8m)")
    ranged_skel = _parse_nearby_entity("skeleton(12m)")
    blocked_skel = _parse_nearby_entity("skeleton(12m,blocked)")
    low_zombie = _parse_nearby_entity("zombie(8m,down-4)")

    assert legacy_creeper.is_hostile and _is_immediate_hostile(legacy_creeper)
    assert close_creeper.is_hostile and _is_immediate_hostile(close_creeper)
    assert cornered_blocked.is_hostile and _is_immediate_hostile(cornered_blocked)
    assert mid_blocked.is_hostile and not _is_immediate_hostile(mid_blocked)
    assert far_blocked.is_hostile and not _is_immediate_hostile(far_blocked)
    assert deep_blocked.is_hostile and not _is_immediate_hostile(deep_blocked)
    assert far_unblocked.is_hostile and not _is_immediate_hostile(far_unblocked)
    assert not neutral_ender.is_hostile and not _is_immediate_hostile(neutral_ender)
    assert hostile_ender.is_hostile and _is_immediate_hostile(hostile_ender)
    assert ranged_skel.is_hostile and _is_immediate_hostile(ranged_skel)
    assert blocked_skel.is_hostile and not _is_immediate_hostile(blocked_skel)
    assert low_zombie.is_hostile and not _is_immediate_hostile(low_zombie)

    # Conservative guard creeper prohibition: block unless blocked AND dist >= 8m
    assert _is_creeper_guard_blocker(legacy_creeper) is True
    assert _is_creeper_guard_blocker(close_creeper) is True
    assert _is_creeper_guard_blocker(mid_blocked) is True
    assert _is_creeper_guard_blocker(far_unblocked) is True
    assert _is_creeper_guard_blocker(far_blocked) is False
    assert _is_creeper_guard_blocker(deep_blocked) is False

    # End-to-end snapshot sanitization preserves full spatial tags without truncation
    tagged_entities = [
        "creeper(9m,down-4,blocked)",
        "enderman(neutral,12m,down-4,blocked)",
        "creeper(11m,up+3)",
    ]
    parsed_snap = sanitize_snapshot_dict({"connected": True, "nearby_entities": tagged_entities})
    assert parsed_snap.nearby_entities == tagged_entities

    dispatched: list[dict[str, Any]] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        return {"ok": True, "accepted": True}

    plugin = make_unit_mc_plugin(bridge=fake_bridge)
    try:
        plugin.apply_snapshot(
            connected_snapshot(
                combat_mode="evade",
                health=18.0,
                nearby_players=["BOISER"],
                nearby_entities=tagged_entities,
            )
        )
        assert plugin.status_dict()["nearby_entities"] == tagged_entities
        assert plugin.brain._has_nearby_hostile(plugin.snapshot) is True
        assert plugin.brain._has_immediate_hostile(plugin.snapshot) is False
        # Unblocked creeper(11m,up+3) still triggers conservative guard prohibition
        assert plugin.brain._has_creeper_or_critical_hp(plugin.snapshot) is True

        # Only blocked >=8m creeper -> guard_player is permitted
        plugin.apply_snapshot(
            connected_snapshot(
                combat_mode="evade",
                health=18.0,
                nearby_players=["BOISER"],
                nearby_entities=["creeper(9m,down-4,blocked)", "enderman(neutral,8m)"],
            )
        )
        assert plugin.brain._has_creeper_or_critical_hp(plugin.snapshot) is False
        guard_screen = parse_screen_decision_result(
            make_cruise_gate_response(
                should_replan=True,
                stance="guard_player",
                stance_confidence=0.92,
                template=None,
            )
        )
        outcome, _hint = await plugin.brain._route_cruise_decision(
            guard_screen, snap=plugin.snapshot
        )
        assert outcome == "handled"
        assert dispatched[-1] == {"action_type": "guard", "target_player": "BOISER"}

        # Blocked <8m creeper still blocks guard_player conservatively
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(
                combat_mode="evade",
                health=18.0,
                nearby_players=["BOISER"],
                nearby_entities=["creeper(6m,blocked)"],
            )
        )
        assert plugin.brain._has_creeper_or_critical_hp(plugin.snapshot) is True
        outcome2, _ = await plugin.brain._route_cruise_decision(guard_screen, snap=plugin.snapshot)
        assert outcome2 == "handled"
        assert plugin.brain._last_reason == "cruise_gate:safety_conservative_evade"
        assert dispatched == []
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_evade_noop_no_backoff_on_blocked_hostile_and_stall_signal() -> None:
    """No-op evade with blocked/distant hostile must not arm backoff and surfaces stall signal."""
    now = [2_000.0]
    bridge_queue: list[dict[str, Any]] = []

    async def fake_bridge(_action: str, _params: dict[str, Any]) -> dict[str, Any]:
        return bridge_queue.pop(0) if bridge_queue else {"ok": True, "accepted": True}

    plugin = make_unit_mc_plugin(clock=lambda: now[0], bridge=fake_bridge)
    try:
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                pos=(10.0, 72.0, -20.0),
                sky_exposed=False,
                combat_mode="evade",
                health=16.7,
                food=16.0,
                nearby_entities=["creeper(9m,blocked)", "creeper(11m,up+3)"],
                nearby_players=[],
            )
        )
        # 1st no-op evade: already_active_no_threat -> no backoff, _consecutive_failures stays 0
        bridge_queue.append(
            {"ok": True, "accepted": True, "already_evading": True, "threats_nearby": False}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="evade", reason="躲避附近苦力怕"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "evade:already_active_no_threat"
        assert plugin.brain._evade_backoff_active is False
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain._evade_noop_streak == 1
        assert (
            plugin.brain._needs_model_judgment_on_idle(plugin.snapshot)
            == "evade_stalled_escape_or_reposition"
        )

        # 2nd no-op evade: already_active_try_shelter_or_gather -> surfaces stall in recent_failures
        now[0] += 30.0
        bridge_queue.append(
            {"ok": True, "accepted": True, "already_evading": True, "threats_nearby": False}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="evade", reason="再次尝试躲避"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert (
            plugin.brain.recent_turns[-1]["outcome"] == "evade:already_active_try_shelter_or_gather"
        )
        assert plugin.brain._evade_backoff_active is False
        assert plugin.brain._evade_noop_streak == 2
        assert plugin.brain._recovery_retry_pending is True
        assert any("evade:noop_stall(x2)" in f for f in plugin.brain._recent_failures_summary())

        # Switching to a productive action clears evade stall streak & failure record
        now[0] += 20.0
        bridge_queue.append({"ok": True, "accepted": True, "block": "stone", "collected_count": 4})
        await plugin.brain._apply_decision(
            McBrainDecision(action="mine", block_type="stone", count=4, reason="改挖石头"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._evade_noop_streak == 0
        assert not any("evade:" in f for f in plugin.brain._recent_failures_summary())

        # Active evade with fled_to still engages backoff cleanly
        now[0] += 20.0
        bridge_queue.append(
            {"ok": True, "accepted": True, "combat_mode": "evade", "fled_to": [28, -5]}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="evade", reason="真逃跑"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "evade:fled"
        assert plugin.brain._evade_backoff_active is True
        assert plugin.brain._evade_noop_streak == 0
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_retreat_eat_anti_stall_loops_escalate_to_layer2() -> None:
    """Prevent 0-Token retreat_eat dead loops on non-critical HP/food, unchanged stats, or caves."""
    now = [3_000.0]
    dispatched: list[dict[str, Any]] = []
    bridge_queue: list[dict[str, Any]] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        return bridge_queue.pop(0) if bridge_queue else {"ok": True, "accepted": True}

    retreat_screen = parse_screen_decision_result(
        make_cruise_gate_response(
            should_replan=True,
            stance="retreat_eat",
            stance_confidence=0.92,
            template=None,
        )
    )
    plugin = make_unit_mc_plugin(clock=lambda: now[0], bridge=fake_bridge)
    try:
        # 1. Live telemetry repro: food=16, health=16.7, cooked_beef:2, blocked creeper -> escalate!
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                pos=(10.0, 72.0, -20.0),
                sky_exposed=False,
                combat_mode="evade",
                health=16.7,
                food=16.0,
                inventory_summary=["cooked_beef:2"],
                safe_food_count=2,
                nearby_entities=["creeper(9m,blocked)"],
                nearby_players=[],
            )
        )
        outcome, hint = await plugin.brain._route_cruise_decision(
            retreat_screen, snap=plugin.snapshot
        )
        assert outcome == "escalate"
        assert hint is not None
        assert hint["hint"] == "evade_stalled_escape_or_reposition"
        assert dispatched == []

        # 2. Actually hungry & hurt (health=10, food=12, cooked_beef:2):
        #    1st turn handles at Layer 1; 2nd turn with unchanged HP & food escalates!
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                pos=(0.0, 64.0, 0.0),
                sky_exposed=True,
                combat_mode="evade",
                health=10.0,
                food=12.0,
                inventory_summary=["cooked_beef:2"],
                safe_food_count=2,
                nearby_entities=["creeper(9m,blocked)"],
                nearby_players=[],
            )
        )
        outcome1, _ = await plugin.brain._route_cruise_decision(
            retreat_screen, snap=plugin.snapshot
        )
        assert outcome1 == "handled"
        assert plugin.brain._last_reason == "cruise_gate:retreat_eat"
        assert plugin.brain._evade_backoff_active is False
        assert dispatched == []  # blocked creeper must not trigger a wasted evade RPC

        now[0] += 45.0
        outcome2, hint2 = await plugin.brain._route_cruise_decision(
            retreat_screen, snap=plugin.snapshot
        )
        assert outcome2 == "escalate"
        assert hint2 is not None
        assert hint2["hint"] == "evade_stalled_escape_or_reposition"

        # 3. Underground & stuck after goto threat interrupts -> escalate with escape advice
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                pos=(10.0, 72.0, -20.0),
                sky_exposed=False,
                combat_mode="evade",
                health=11.0,
                food=13.0,
                inventory_summary=["cooked_beef:2"],
                safe_food_count=2,
                nearby_entities=["creeper(6m)"],
                nearby_players=[],
            )
        )
        plugin.brain._last_turn_snapshot = None
        plugin.brain._last_reason = ""
        plugin.brain._record_underground_nav_interrupt("goto", "interrupted_by_threat", now[0])
        plugin.brain._record_underground_nav_interrupt(
            "goto", "interrupted_by_threat", now[0] + 10.0
        )
        outcome3, hint3 = await plugin.brain._route_cruise_decision(
            retreat_screen, snap=plugin.snapshot
        )
        assert outcome3 == "escalate"
        assert hint3 is not None
        assert hint3["hint"] == "underground_escape_advice"
        assert "target_y=88" in hint3["underground_escape_advice"]
        assert "mode='staircase'" in hint3["underground_escape_advice"]
        assert "count=12" in hint3["underground_escape_advice"]

        # 4. Confirmed no-op evade on boundary creeper(9m) (rounded from 8.6m) must NOT arm backoff
        dispatched.clear()
        plugin.brain._nav.nav_interrupt_times.clear()
        plugin.brain._last_turn_snapshot = None
        plugin.brain._last_reason = ""
        plugin.brain._evade_backoff_active = False
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                pos=(0.0, 64.0, 0.0),
                sky_exposed=True,
                combat_mode="evade",
                health=10.0,
                food=12.0,
                inventory_summary=["cooked_beef:2"],
                safe_food_count=2,
                nearby_entities=["creeper(9m)"],
                nearby_players=[],
            )
        )
        bridge_queue.append(
            {"ok": True, "accepted": True, "already_evading": True, "threats_nearby": False}
        )
        outcome4, _ = await plugin.brain._route_cruise_decision(
            retreat_screen, snap=plugin.snapshot
        )
        assert outcome4 == "handled"
        assert dispatched == [{"action_type": "evade"}]
        assert plugin.brain._evade_backoff_active is False

        # Contrast: when L0 reports actual flee on creeper(6m), backoff IS armed
        plugin.brain._last_turn_snapshot = None
        plugin.brain._last_reason = ""
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                pos=(0.0, 64.0, 0.0),
                sky_exposed=True,
                combat_mode="evade",
                health=10.0,
                food=12.0,
                inventory_summary=["cooked_beef:2"],
                safe_food_count=2,
                nearby_entities=["creeper(6m)"],
                nearby_players=[],
            )
        )
        bridge_queue.append(
            {"ok": True, "accepted": True, "threats_nearby": True, "fled_to": [14, -6]}
        )
        outcome5, _ = await plugin.brain._route_cruise_decision(
            retreat_screen, snap=plugin.snapshot
        )
        assert outcome5 == "handled"
        assert plugin.brain._evade_backoff_active is True
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_underground_stall_escape_guidance_and_idle_escalation() -> None:
    """2+ underground goto/explore failures inject escape advice and bypass keep_current/relay."""
    now = [4_000.0]
    bridge_queue: list[dict[str, Any]] = []
    seen_payloads: list[dict[str, Any]] = []

    async def fake_bridge(_action: str, _params: dict[str, Any]) -> dict[str, Any]:
        return bridge_queue.pop(0) if bridge_queue else {"ok": True, "accepted": True}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return make_cruise_gate_response(
            should_replan=False,
            stance="keep_current",
            replan_type="binary",
            template=None,
        )

    async def fake_generate(_scene: str, payload: dict[str, Any], **_kw: Any) -> str:
        seen_payloads.append(payload)
        return make_decision_json(
            "mine",
            mode="staircase",
            target_y=88,
            count=12,
            reason="洞口受阻，向上挖安全阶梯回地表",
        )

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
        brain_config=McBrainConfig(failure_window_seconds=600.0),
    )
    try:
        underground_snap = connected_snapshot(
            dimension="overworld",
            pos=(10.0, 72.0, -20.0),
            sky_exposed=False,
            in_shelter=False,
            combat_mode="evade",
            nearby_entities=["creeper(9m,blocked)"],
            nearby_players=[],
        )
        plugin.apply_snapshot(underground_snap)
        plugin.brain._first_cruise_pending = False

        # 1st goto interrupted by creeper, then an evade turn, then 2nd goto interrupted
        bridge_queue.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "interrupted_by_threat",
                "threat_mob": "creeper",
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=15, y=84, z=-10, reason="回cave_entry"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain._is_underground_stalled(plugin.snapshot) is False

        now[0] += 12.0
        bridge_queue.append(
            {"ok": True, "accepted": True, "already_evading": True, "threats_nearby": False}
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="evade", reason="先观望"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )

        now[0] += 15.0
        bridge_queue.append(
            {
                "ok": False,
                "accepted": True,
                "reason": "interrupted_by_threat",
                "threat_mob": "creeper",
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=15, y=84, z=-10, reason="再回cave_entry"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain._is_underground_stalled(plugin.snapshot) is True

        # Active goto relay must NOT 0-Token retry while stalled underground
        plugin.brain._goto_relay = {
            "target": (15.0, 84.0, -10.0),
            "dimension": "overworld",
            "segments": 1,
            "stalls": 0,
            "best_dist": 20.0,
            "best_horiz": 11.0,
            "auto_plan": "继续分段前往(15,84,-10)",
            "auto_continue": True,
        }
        assert (
            await plugin.brain._try_fast_goto_relay_continue(
                snap=plugin.snapshot, now=now[0], threat_recheck=False
            )
            is False
        )
        plugin.brain._goto_relay = None

        # Even if Layer 1 returns keep_current and threat_recheck cleared, cruise escalates
        plugin.brain._threat_interrupt_pending = False
        assert (
            plugin.brain._needs_model_judgment_on_idle(plugin.snapshot)
            == "underground_escape_advice"
        )
        bridge_queue.append(
            {
                "ok": True,
                "accepted": True,
                "direction": "up",
                "reached_surface": False,
                "steps_completed": 10,
                "current_y": 82,
            }
        )
        await plugin.brain._execute_cycle("cruise")
        assert len(seen_payloads) == 1
        hint = seen_payloads[-1]["routing_hint"]
        assert hint["hint"] == "underground_escape_advice"
        assert "target_y=88" in hint["underground_escape_advice"]
        assert "count=12" in hint["underground_escape_advice"]

        # Verify target_y clamping at Y=110 -> 120 and mountain cave Y=125 -> 141 (never downward)
        hint_110: dict[str, Any] = {}
        plugin.brain._attach_underground_escape_advice(
            hint_110,
            sanitize_snapshot_dict(connected_snapshot(pos=(0.0, 110.0, 0.0), sky_exposed=False)),
        )
        assert "target_y=120" in hint_110["underground_escape_advice"]

        hint_125: dict[str, Any] = {}
        plugin.brain._attach_underground_escape_advice(
            hint_125,
            sanitize_snapshot_dict(connected_snapshot(pos=(0.0, 125.0, 0.0), sky_exposed=False)),
        )
        assert "target_y=141" in hint_125["underground_escape_advice"]

        # Non-overworld, sheltered, or surface snapshots must NOT report underground stall
        assert (
            plugin.brain._is_underground_stalled(
                sanitize_snapshot_dict(
                    connected_snapshot(dimension="the_nether", sky_exposed=False)
                )
            )
            is False
        )
        assert (
            plugin.brain._is_underground_stalled(
                sanitize_snapshot_dict(
                    connected_snapshot(dimension="overworld", sky_exposed=False, in_shelter=True)
                )
            )
            is False
        )
        assert (
            plugin.brain._is_underground_stalled(
                sanitize_snapshot_dict(connected_snapshot(dimension="overworld", sky_exposed=True))
            )
            is False
        )

        # Window expiration clears stall detection
        now[0] += 700.0
        assert plugin.brain._is_underground_stalled(plugin.snapshot, now=now[0]) is False

        # Non-threat goto:path_stuck + explore:failed also trigger stall
        plugin.brain._record_action_failure("goto", "goto:path_stuck", now[0])
        plugin.brain._record_action_failure("explore", "explore:failed", now[0] + 5.0)
        assert plugin.brain._is_underground_stalled(plugin.snapshot, now=now[0] + 10.0) is True
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mine_staircase_upward_dispatch_outcomes_artifacts_and_cave_entry_cleanup() -> None:
    """Verify upward mine(staircase) validation, formatting, cave cleanup, and goal artifacts."""
    now = [5_000.0]
    dispatched: list[dict[str, Any]] = []
    bridge_queue: list[dict[str, Any]] = []

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        return bridge_queue.pop(0) if bridge_queue else {"ok": True, "accepted": True}

    plugin = make_unit_mc_plugin(clock=lambda: now[0], bridge=fake_bridge)
    try:
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                pos=(10.0, 72.0, -20.0),
                sky_exposed=False,
                cave_entry_pos=(15.0, 84.0, -10.0),
                nearby_players=[],
            )
        )
        plugin.brain._underground_active = True
        plugin.brain._active_cave_entry = [15, 84, -10]
        plugin.brain._active_cave_dim = "overworld"
        plugin.brain._record_underground_nav_interrupt("goto", "interrupted_by_threat", now[0])
        plugin.brain._record_underground_nav_interrupt("goto", "interrupted_by_threat", now[0] + 5)

        # 1. Intermediate upward staircase step -> mine:staircase_up(...) and preserves cave_entry
        bridge_queue.append(
            {
                "ok": True,
                "accepted": True,
                "direction": "up",
                "reached_surface": False,
                "steps_completed": 8,
                "current_y": 80,
                "collected_count": 20,
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="mine",
                mode="staircase",
                target_y=88,
                count=12,
                reason="向上挖阶梯脱困",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "mine",
            "count": 12,
            "mode": "staircase",
            "target_y": 88,
        }
        assert plugin.brain.recent_turns[-1]["outcome"] == "mine:staircase_up(8steps,Y=80)"
        assert plugin.brain._active_cave_entry == [15, 84, -10]
        assert "向上掘进阶梯" in plugin.brain._session_milestones

        # 2. Partial upward staircase step -> recognizes steps_completed partial progress
        bridge_queue.append(
            {
                "ok": False,
                "accepted": True,
                "partial": True,
                "reason": "step_limit_reached",
                "direction": "up",
                "steps_completed": 4,
                "current_y": 84,
                "collected_count": 0,
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="mine",
                mode="staircase",
                target_y=320,
                count=12,
                reason="继续向上掘进到边界高度",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1]["target_y"] == 320
        assert plugin.brain.recent_turns[-1]["outcome"] == "mine:staircase_up(4steps,Y=84,partial)"
        assert plugin.brain._consecutive_failures == 0

        # 3. Reached surface -> mine:ascend_surface(Y=88) and clears cave_entry + stall state
        bridge_queue.append(
            {
                "ok": True,
                "accepted": True,
                "direction": "up",
                "reached_surface": True,
                "steps_completed": 6,
                "current_y": 88,
            }
        )
        await plugin.brain._apply_decision(
            McBrainDecision(
                action="mine",
                mode="staircase",
                target_y=96,
                count=12,
                reason="挖穿回地表",
            ),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "mine:ascend_surface(Y=88)"
        assert plugin.brain._active_cave_entry is None
        assert plugin.brain._underground_active is False
        assert len(plugin.brain._nav.nav_interrupt_times) == 0
        assert plugin.brain._is_underground_stalled(plugin.snapshot) is False
        assert "阶梯脱困重返地表" in plugin.brain._session_milestones

        # 4. dispatch_goal preserves upward staircase artifacts via sanitize_goal_artifacts
        bridge_queue.append(
            {
                "ok": True,
                "accepted": True,
                "mode": "staircase",
                "direction": "up",
                "reached_surface": True,
                "steps_completed": 9,
                "current_y": 86,
            }
        )
        goal_res = await plugin.dispatch_goal(
            {"action_type": "mine", "mode": "staircase", "target_y": 96, "count": 12}
        )
        assert goal_res["ok"] is True
        assert goal_res["artifacts"]["direction"] == "up"
        assert goal_res["artifacts"]["reached_surface"] is True
        assert goal_res["artifacts"]["steps_completed"] == 9
        assert goal_res["artifacts"]["current_y"] == 86
    finally:
        await plugin.close()


def test_strategy_prompt_documents_bidirectional_staircase_prep_reclaim_and_entity_tags() -> None:
    """Verify P2 prompt updates remain concise and preserve all existing contract markers."""
    assert len(MC_PLAY_TASK_INSTRUCTION) <= 2300
    assert "enderman(neutral)" in MC_PLAY_TASK_INSTRUCTION
    assert "drop_junk" in MC_PLAY_TASK_INSTRUCTION
    assert "staircase" in MC_PLAY_TASK_INSTRUCTION
    assert "charcoal" in MC_PLAY_TASK_INSTRUCTION
    assert "safe_food_count>=4" in MC_PLAY_TASK_INSTRUCTION
    assert "reclaim_station" in MC_PLAY_TASK_INSTRUCTION
    assert "nearby_entities" in MC_PLAY_TASK_INSTRUCTION
    assert "blocked" in MC_PLAY_TASK_INSTRUCTION
    # Sanity check MC_PLAY_TASK_INSTRUCTION is valid UTF-8 JSON-serializable string
    assert json.loads(json.dumps(MC_PLAY_TASK_INSTRUCTION)) == MC_PLAY_TASK_INSTRUCTION
