"""Persisted cave recovery, unattended session health and ore preflight."""

from typing import Any

import pytest

from plugins.minecraft.play_brain import McBrainDecision
from tests.helpers.mc_play_brain import make_unit_mc_plugin
from tests.test_mc_play_brain_tasks import cave_snapshot, solo


def stranded(**changes: Any) -> dict[str, Any]:
    return cave_snapshot(
        **{
            "pos": [0.3, 58, 0.3],
            "sky_light": 0,
            "exit_terrain": 1223694692,
            "pickaxe_uses": 68,
            "inventory_counts": {"stone_pickaxe": 1, "torch": 11, "bread": 1},
            "safe_food_count": 1,
            "cave_entry_pos": None,
            **changes,
        }
    )


def old_save() -> dict[str, Any]:
    return {
        "mc_progression_state": {
            "survival_task": {
                "version": 1,
                "phase": "recover",
                "target": "explore",
                "outcome": "blocked",
                "suspended": "mine:vein:coal_ore",
                "cave": {
                    "entry": [-1.1, 68.3, 2.5],
                    "pos": [0, 58, 0],
                    "terrain": 1223694692,
                    "tools": 68,
                    "can_craft": False,
                    "tried_walk": True,
                    "tried_move": True,
                    "blocked_steps": 2,
                },
            }
        }
    }


async def test_old_cave_gets_one_immediate_probe_then_backoff_across_restart():
    kv = old_save()
    now = [1_000_000.0]
    calls = []

    async def bridge(_verb, params, **kwargs):
        calls.append(params)
        return {"ok": False, "reason": "no_safe_ascent", "snapshot": stranded()}

    for delay in (1800, 7200, 21600, 21600):
        p = make_unit_mc_plugin(node_call=bridge, kv_store=kv, clock=lambda: now[0])
        try:
            await p.brain.load_waypoints()
            p.apply_snapshot(stranded())
            count = len(calls)
            await p.brain.step_once("cruise")
            assert len(calls) == count + 1
            assert calls[-1]["escape_only"] and calls[-1]["count"] == 1
            assert calls[-1]["exit_hint"] == [-1.1, 68.3, 2.5]
            now[0] += delay - 1
            await p.brain.step_once("cruise")
            assert len(calls) == count + 1
            assert await p.brain.save_progression_state()
            now[0] += 1
        finally:
            await p.close()


async def test_cave_probe_honors_holds_and_reacts_to_real_ascent():
    calls = []
    now = [12000.0]

    async def bridge(_verb, params, **kwargs):
        calls.append(params)
        if len(calls) == 1:
            return {"ok": False, "reason": "no_safe_ascent"}
        if len(calls) == 2:
            return {
                "ok": False,
                "outcome": "progressed",
                "partial": True,
                "direction": "up",
                "steps_completed": 1,
                "snapshot": stranded(pos=[0, 59, 1], exit_terrain=901),
            }
        return {
            "ok": True,
            "direction": "up",
            "steps_completed": 1,
            "reached_surface": True,
            "snapshot": solo(pos=[0, 60, 2]),
        }

    p = make_unit_mc_plugin(node_call=bridge, kv_store=old_save(), clock=lambda: now[0])
    try:
        await p.brain.load_waypoints()
        for mode in ("manual_hold", "hazard_water", "evade_active"):
            p.apply_snapshot(stranded(reflex_modes=[mode]))
            await p.brain.step_once("cruise")
        assert not calls
        p.apply_snapshot(stranded())
        await p.brain.step_once("cruise")
        assert p.brain._objective.cave.backoff == 1
        p.apply_snapshot(stranded(exit_terrain=900))
        await p.brain.step_once("cruise")
        assert p.brain._objective.cave.backoff == 0
        await p.brain.step_once("cruise")
        assert len(calls) == 3 and all(c.get("escape_only") for c in calls)
        assert p.brain._objective.cave is None
    finally:
        await p.close()


@pytest.mark.parametrize(("action", "mode"), [("mine", "vein"), ("mine", ""), ("gather", "")])
@pytest.mark.parametrize(
    ("picks", "uses", "bread", "light", "expected"),
    [
        (1, 68, 1, 11, "stone_pickaxe"),
        (2, 27, 4, 4, "stone_pickaxe"),
        (2, 150, 1, 4, "bread"),
        (2, 150, 4, 2, "torch"),
        (2, 150, 4, 4, "ore"),
        (2, None, 4, 4, "idle"),
    ],
)
async def test_vein_preflight_and_player_override(
    action, mode, picks, uses, bread, light, expected
):
    calls = []

    async def bridge(_verb, params):
        calls.append(params)
        return {"ok": False, "reason": "path_stuck"}

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        p.apply_snapshot(
            solo(
                pickaxe_uses=uses,
                safe_food_count=bread,
                inventory_counts={"stone_pickaxe": picks, "torch": light, "bread": bread},
            )
        )
        for trigger in ("cruise", "player_chat"):
            await p.brain._apply_decision(
                McBrainDecision(action=action, mode=mode, block_type="coal_ore", count=4),
                snap=p.snapshot,
                speaking_player="",
                trigger=trigger,
                input_summary="mine",
            )
        assert calls[0].get("item_name", calls[0]["action_type"]) == (
            action if expected == "ore" else expected
        )
        assert calls[1]["action_type"] == action
    finally:
        await p.close()


async def test_repeated_stationary_sessions_alert_once_and_only_defer_planner():
    now = [1_000_000.0]
    kv = {}
    alerts = []
    calls = []

    async def emit(kind, payload, **kwargs):
        if kind == "mc_survival_stalled":
            alerts.append(payload)

    async def bridge(_verb, params):
        calls.append(params)
        return {"ok": True, "accepted": True}

    async def push_status(_status, **kwargs):
        pass

    for index in range(3):
        p = make_unit_mc_plugin(
            clock=lambda: now[0],
            kv_store=kv,
            bridge=bridge,
            emit_world_event=emit,
            push_status=push_status,
        )
        try:
            await p.brain.load_waypoints()
            await p.update_snapshot(stranded())
            now[0] += 1200
            await p.update_snapshot(stranded())
            await p.update_snapshot({"connected": False})
            await p.update_snapshot({"connected": False})
            assert p.brain.watch.history.count == index + 1
            assert len(alerts) == min(index, 1)
            if index:
                result = await p.dispatch_goal({"action_type": "connect"}, planner_session=True)
                assert result["reason"] == "mc_stalled_backoff" and not calls
                assert result["artifacts"]["not_dispatched"]
                assert alerts[0]["sessions"] == 2
                if index == 2:
                    assert (await p.dispatch_goal({"action_type": "connect"}))["ok"]
                    assert len(calls) == 1
                    await p.update_snapshot(stranded(pos=[5, 60, 3]))
                    assert p.brain.watch.history is None
            assert await p.brain.save_progression_state()
        finally:
            await p.close()
        now[0] += 3600


@pytest.mark.parametrize(
    "change",
    [
        {"pos": [3, 58, 0]},
        {"inventory_counts": {"torch": 4}},
        {"nearby_players": ["Alex"]},
        {"reflex_modes": ["manual_hold"]},
        {"in_shelter": True},
        {"is_sleeping": True},
        {"paused": True},
        {"combat_mode": "guard"},
    ],
)
async def test_no_stall_for_actual_activity_and_intentional_holds(change):
    now = [500.0]
    p = make_unit_mc_plugin(clock=lambda: now[0])
    try:
        await p.update_snapshot(stranded())
        now[0] += 500
        await p.update_snapshot(stranded(**change))
        now[0] += 500
        await p.update_snapshot(stranded())
        await p.update_snapshot({"connected": False})
        assert p.brain.watch.history is None
    finally:
        await p.close()


async def test_disconnect_and_inherited_rpc_fields_cannot_create_stationary_samples():
    now = [500.0]
    p = make_unit_mc_plugin(clock=lambda: now[0])
    try:
        await p.update_snapshot(stranded())
        now[0] += 600
        p.ingest_rpc_snapshot({"snapshot": {"pos": [0.3, 58, 0.3]}})
        p.ingest_rpc_snapshot({"snapshot": {"inventory_counts": stranded()["inventory_counts"]}})
        await p.update_snapshot({"connected": False})
        assert p.brain.watch.history is None
    finally:
        await p.close()


async def test_spawn_sync_and_a_failed_alert_preserve_the_streak_across_restarts():
    kv = {}
    now = [500.0]
    attempts = []

    async def emit(kind, payload, **kwargs):
        if kind == "mc_survival_stalled":
            attempts.append(kwargs["business_key"])
            if len(attempts) == 1:
                raise RuntimeError("bus down")

    async def push_status(_status, **kwargs):
        pass

    for index in range(3):
        p = make_unit_mc_plugin(
            clock=lambda: now[0],
            kv_store=kv,
            emit_world_event=emit,
            push_status=push_status,
        )
        try:
            await p.brain.load_waypoints()
            if index == 2:
                assert p.brain.watch.history.pending
                await p.brain.flush_stall_alert()
                await p.brain.flush_stall_alert()
                assert not p.brain.watch.history.pending
                assert len(attempts) == 2 and attempts[0] == attempts[1]
                assert p.brain.watch.delay(now[0]) == 3570
                break
            await p.update_snapshot(stranded(inventory_counts={}))
            now[0] += 2
            await p.update_snapshot(stranded())
            now[0] += 1200
            await p.update_snapshot(stranded())
            await p.update_snapshot({"connected": False})
            assert p.brain.watch.history.count == index + 1
            assert await p.brain.save_progression_state()
            now[0] += 30
        finally:
            await p.close()


async def test_shore_search_recovers_after_repeated_failures_and_verifies_landing():
    calls = []
    now = [500.0]

    async def bridge(_verb, params, **kwargs):
        calls.append(params)
        return {
            "ok": True,
            "moved_blocks": 5,
            "snapshot": {"in_water": len(calls) < 3},
        }

    p = make_unit_mc_plugin(node_call=bridge, clock=lambda: now[0])
    try:
        p.apply_snapshot(solo(in_water=True, nearby_entities=["drowned(17m)"]))
        p.brain._goto_relay = {
            "dimension": "overworld",
            "target": (230, 64, 120),
            "auto_continue": True,
        }
        for i in range(2):
            await p.brain.step_once("cruise")
            assert p.brain._objective.target == "explore:shore"
            assert p.brain._objective.outcome == "blocked"
            assert "explore:shore" in p.brain._objective.summary(p.snapshot, now[0])["avoid_here"]
            now[0] += 3
            await p.brain.step_once("cruise")
            assert len(calls) == i + 1
            now[0] += 4
            assert (
                "explore:shore" not in p.brain._objective.summary(p.snapshot, now[0])["avoid_here"]
            )
        await p.brain.step_once("cruise")
        assert p.brain._objective.outcome == "completed"
        assert not p.snapshot.in_water
        assert calls == [{"action_type": "explore", "walk_only": True, "timeout_ms": 12000}] * 3
        assert not p.brain._objective.blocked("explore", p.snapshot, now[0])
    finally:
        await p.close()


@pytest.mark.parametrize(
    "excluded_override",
    [
        {"paused": True},
        {"in_shelter": True},
        {"is_sleeping": True},
    ],
)
async def test_excluded_spawn_empty_bag_within_grace_preserves_stall_history(excluded_override):
    kv = {}
    now = [500.0]

    async def emit(_kind, _payload, **kwargs):
        pass

    async def push_status(_status, **kwargs):
        pass

    # Build a persisted 2-session stalled streak first.
    for _ in range(2):
        p = make_unit_mc_plugin(
            clock=lambda: now[0],
            kv_store=kv,
            emit_world_event=emit,
            push_status=push_status,
        )
        try:
            await p.brain.load_waypoints()
            await p.update_snapshot(stranded())
            now[0] += 1200
            await p.update_snapshot(stranded())
            await p.update_snapshot({"connected": False})
            assert await p.brain.save_progression_state()
        finally:
            await p.close()
        now[0] += 30

    # Reconnect in an excluded state with a pre-slot-sync empty inventory frame.
    p = make_unit_mc_plugin(
        clock=lambda: now[0],
        kv_store=kv,
        emit_world_event=emit,
        push_status=push_status,
    )
    try:
        await p.brain.load_waypoints()
        assert p.brain.watch.history is not None and p.brain.watch.history.count == 2
        await p.update_snapshot(stranded(inventory_counts={}, **excluded_override))
        assert p.brain.watch.history is not None
        assert p.brain.watch.delay(now[0]) > 0
        # Slot sync arrives with the same inventory -> streak preserved.
        now[0] += 2
        await p.update_snapshot(stranded(**excluded_override))
        assert p.brain.watch.history is not None and p.brain.watch.history.count == 2
        # Real inventory change still clears the streak immediately.
        now[0] += 2
        await p.update_snapshot(stranded(inventory_counts={"torch": 4}, **excluded_override))
        assert p.brain.watch.history is None
    finally:
        await p.close()


async def test_excluded_spawn_truly_empty_bag_clears_after_grace():
    kv = {}
    now = [500.0]

    async def emit(_kind, _payload, **kwargs):
        pass

    async def push_status(_status, **kwargs):
        pass

    p = make_unit_mc_plugin(
        clock=lambda: now[0],
        kv_store=kv,
        emit_world_event=emit,
        push_status=push_status,
    )
    try:
        await p.update_snapshot(stranded())
        now[0] += 1200
        await p.update_snapshot(stranded())
        await p.update_snapshot({"connected": False})
        assert await p.brain.save_progression_state()
    finally:
        await p.close()

    now[0] += 30
    p = make_unit_mc_plugin(
        clock=lambda: now[0],
        kv_store=kv,
        emit_world_event=emit,
        push_status=push_status,
    )
    try:
        await p.brain.load_waypoints()
        await p.update_snapshot(stranded(inventory_counts={}, paused=True))
        assert p.brain.watch.history is not None
        now[0] += 20
        await p.update_snapshot(stranded(inventory_counts={}, paused=True))
        assert p.brain.watch.history is None
    finally:
        await p.close()


async def test_drop_junk_busy_is_treated_as_transient_and_not_recorded_as_blockage():
    now = [500.0]

    async def bridge(_verb, _params, **kwargs):
        return {"ok": False, "reason": "drop_junk_busy"}

    p = make_unit_mc_plugin(node_call=bridge, clock=lambda: now[0])
    try:
        p.apply_snapshot(solo())
        await p.brain._apply_decision(
            McBrainDecision(action="drop_junk", reason="clean_bag"),
            snap=p.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="",
        )
        assert not p.brain._objective.stalled
    finally:
        await p.close()
