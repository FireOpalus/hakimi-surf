"""Tests for MC explore progress, segmented goto relays, and cave-entry descent tracking."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError

from plugins.minecraft.play_brain import (
    MC_PLAY_TASK_INSTRUCTION,
    McBrainConfig,
    McBrainDecision,
)
from plugins.minecraft.plugin_main import MinecraftSnapshot
from tests.helpers.mc_play_brain import connected_snapshot, make_unit_mc_plugin


@pytest.mark.asyncio
async def test_mc_explore_progress_neutral_enderman_and_moved_blocks_artifact() -> None:
    """Verify neutral enderman filtering, explore distance outcomes, and moved_blocks artifact."""
    assert len(MC_PLAY_TASK_INSTRUCTION) <= 2300
    assert "enderman(neutral)" in MC_PLAY_TASK_INSTRUCTION

    bridge_queue: list[dict[str, Any]] = [
        {"ok": True, "accepted": True, "moved_blocks": 14, "summary": "探索至(14,0) 移动14格"},
        {
            "ok": False,
            "accepted": True,
            "reason": "no_movement_progress",
            "moved_blocks": 0,
            "summary": "探索未能产生有效位移",
        },
        {"ok": True, "accepted": True, "moved_blocks": 9, "summary": "探索至(9,0) 移动9格"},
    ]

    async def fake_bridge(_action: str, _params: dict[str, Any]) -> dict[str, Any]:
        return bridge_queue.pop(0)

    plugin = make_unit_mc_plugin(bridge=fake_bridge)

    try:
        # 1. enderman(neutral) is not treated as an active hostile; provoked enderman is
        neutral_snap = connected_snapshot(nearby_entities=["enderman(neutral)", "cow"])
        plugin.apply_snapshot(neutral_snap)
        assert plugin.snapshot.nearby_entities == ["enderman(neutral)", "cow"]
        assert plugin.brain._has_nearby_hostile(plugin.snapshot) is False

        provoked_snap = connected_snapshot(nearby_entities=["enderman"])
        plugin.apply_snapshot(provoked_snap)
        assert plugin.brain._has_nearby_hostile(plugin.snapshot) is True

        # 2. explore outcomes surface real distance and no_movement_progress failure
        await plugin.brain._apply_decision(
            McBrainDecision(action="explore", reason="向平原探索", next_goal="找树林"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "explored:14m"

        await plugin.brain._apply_decision(
            McBrainDecision(action="explore", reason="继续探索", next_goal="找树林"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "explore:no_movement_progress"
        assert plugin.brain._recovery_retry_pending is True

        # 3. dispatch_goal exposes moved_blocks in artifacts
        goal_res = await plugin.dispatch_goal({"action_type": "explore"})
        assert goal_res["ok"] is True
        assert goal_res["artifacts"]["moved_blocks"] == 9
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_goto_segmented_relay_xz_first_y_converge_chaining_and_stall_guard() -> None:
    """Verify >128m segmented goto relay, XZ-first->Y convergence, chaining, and stall bounds."""
    now = [6_000.0]
    dispatched: list[dict[str, Any]] = []
    bridge_mode = "advance"

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            max_goto_distance=512.0,
            goto_segment_distance=56.0,
            goto_y_converge_horiz=16.0,
            max_goto_relay_segments=12,
            max_goto_relay_stalls=2,
            chained_step_interval_seconds=15.0,
            solo_chained_step_interval_seconds=40.0,
        ),
    )

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        assert action == "mc.dispatch_goal"
        dispatched.append(dict(params))
        if bridge_mode == "advance":
            wx, wy, wz = float(params["x"]), float(params["y"]), float(params["z"])
            cur = plugin.snapshot.pos
            moved = (
                int(round(abs(wx - cur[0]) + abs(wy - cur[1]) + abs(wz - cur[2])))
                if isinstance(cur, tuple)
                else 56
            )
            plugin.apply_snapshot(connected_snapshot(pos=(wx, wy, wz), nearby_players=[]))
            return {
                "ok": True,
                "accepted": True,
                "moved_blocks": moved,
                "snapshot": {"pos": [wx, wy, wz]},
            }
        if bridge_mode == "stuck":
            return {"ok": False, "accepted": True, "reason": "path_stuck", "moved_blocks": 0}
        if bridge_mode == "zero_progress_ok":
            cur = plugin.snapshot.pos
            pos_list = list(cur) if isinstance(cur, tuple) else [0.0, 64.0, 0.0]
            return {
                "ok": True,
                "accepted": True,
                "moved_blocks": 0,
                "snapshot": {"pos": pos_list},
            }
        return {"ok": True, "accepted": True}

    plugin._call_bridge = fake_bridge  # type: ignore[method-assign]

    try:
        # 1. 164m distant surface furnace landmark: 3 hops (56 -> 112 -> 164), no false failure
        plugin.apply_snapshot(connected_snapshot(pos=(0.0, 64.0, 0.0), nearby_players=[]))
        plugin.brain._first_cruise_pending = False

        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=164, y=64, z=0, reason="回远处熔炉"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "goto",
            "x": 56.0,
            "y": 64.0,
            "z": 0.0,
            "xz_only": True,
        }
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:partial(56m,rem=108m)"
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain._chain_next_step is True
        assert plugin.brain._active_plan == "继续分段前往(164,64,0)"
        assert plugin.brain._goto_relay is not None
        assert plugin.brain._goto_relay["auto_continue"] is True
        assert plugin.brain._compute_cruise_interval(plugin.snapshot, now[0]) == pytest.approx(2.0)

        # State exposes goto_relay and Layer 1 keep_current escalates with goto_relay_pending
        st = plugin.brain._state_payload(plugin.snapshot)
        assert st["goto_relay"]["target"] == [164, 64, 0]
        assert st["goto_relay"]["segments"] == 1
        assert st["goto_relay"]["remaining_dist"] == pytest.approx(108.0)
        assert plugin.brain._needs_model_judgment_on_idle(plugin.snapshot) == "goto_relay_pending"

        # Hop 2 -> (112, 64, 0), Hop 3 -> direct final (164, 64, 0)
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=164, y=64, z=0, reason="继续中继"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "goto",
            "x": 112.0,
            "y": 64.0,
            "z": 0.0,
            "xz_only": True,
        }
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:partial(56m,rem=52m)"

        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=164, y=64, z=0, reason="最后一段到达"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {"action_type": "goto", "x": 164.0, "y": 64.0, "z": 0.0}
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:(164,64,0)"
        assert plugin.brain._goto_relay is None
        assert plugin.brain._active_plan == ""

        # 2. XZ-first -> Y-convergence for distant deep target (164, -20, 0) from (0, 64, 0)
        dispatched.clear()
        plugin.apply_snapshot(connected_snapshot(pos=(0.0, 64.0, 0.0), nearby_players=[]))
        expected_hops = [
            (56.0, 64.0, 0.0),  # XZ hop 1 (Y stays safe at 64)
            (112.0, 64.0, 0.0),  # XZ hop 2 (Y stays safe at 64)
            (164.0, 64.0, 0.0),  # Finish XZ before converging Y
            (164.0, 8.0, 0.0),  # Converge Y in bounded 56m vertical step
            (164.0, -20.0, 0.0),  # Final arrival
        ]
        for idx, exp in enumerate(expected_hops):
            await plugin.brain._apply_decision(
                McBrainDecision(action="goto", x=164, y=-20, z=0, reason=f"hop_{idx}"),
                snap=plugin.snapshot,
                speaking_player="",
                trigger="cruise",
                input_summary="cruise",
            )
            assert (dispatched[-1]["x"], dispatched[-1]["y"], dispatched[-1]["z"]) == exp
        assert plugin.brain._goto_relay is None
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:(164,-20,0)"

        # 2b. Short-XZ + deep-Y leg (horiz=18, dy=-94): horizontal progress must NOT false-stall
        dispatched.clear()
        plugin.apply_snapshot(connected_snapshot(pos=(0.0, 64.0, 0.0), nearby_players=[]))
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=18, y=-30, z=0, reason="short_xz_deep_y"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched[-1] == {
            "action_type": "goto",
            "x": 18.0,
            "y": 64.0,
            "z": 0.0,
            "xz_only": True,
        }
        assert plugin.brain._goto_relay is not None
        assert plugin.brain._goto_relay["stalls"] == 0

        # 3. Sanity ceiling still rejects absurd coords (e.g. 2000m)
        dispatched.clear()
        plugin.apply_snapshot(connected_snapshot(pos=(0.0, 64.0, 0.0), nearby_players=[]))
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=2000, y=64, z=0, reason="absurd_coord"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert dispatched == []
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:distance_exceeded(2000m)"

        # 4. Stall guard terminates permanently blocked relay cleanly (both path_stuck & 0m ok)
        bridge_mode = "stuck"
        plugin.apply_snapshot(connected_snapshot(pos=(0.0, 64.0, 0.0), nearby_players=[]))
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=180, y=64, z=0, reason="blocked_1"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:path_stuck"
        assert plugin.brain._goto_relay is not None
        assert plugin.brain._goto_relay["stalls"] == 1

        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=180, y=64, z=0, reason="blocked_2"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:relay_stalled"
        assert plugin.brain._goto_relay is None
        assert plugin.brain._recovery_retry_pending is False
        assert plugin.brain._chain_next_step is False

        # A new attempt is allowed after the local cooldown. Zero-progress ok
        # responses also trip the stall guard on the second stalled hop.
        now[0] += 301.0
        bridge_mode = "zero_progress_ok"
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=180, y=64, z=0, reason="zero_1"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._goto_relay is not None
        assert plugin.brain._goto_relay["stalls"] == 1

        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=180, y=64, z=0, reason="zero_2"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:relay_stalled"
        assert plugin.brain._goto_relay is None
        assert plugin.brain._recovery_retry_pending is False

        # 5. Segment cap terminates cleanly
        bridge_mode = "advance"
        plugin.brain.config.max_goto_relay_segments = 2
        plugin.apply_snapshot(connected_snapshot(pos=(0.0, 64.0, 0.0), nearby_players=[]))
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=300, y=64, z=0, reason="cap_1"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._goto_relay is not None
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=300, y=64, z=0, reason="cap_2"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:relay_limit_reached"
        assert plugin.brain._goto_relay is None
        assert plugin.brain._recovery_retry_pending is False
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_cave_entry_descent_tracking_rare_association_and_respawn_navigation() -> None:
    """Verify surface->cave descent detection, cave_entry pinning, rare_* linking, and fallback."""
    now = [7_000.0]
    kv_store: dict[str, Any] = {}
    plugin = make_unit_mc_plugin(clock=lambda: now[0], kv_store=kv_store)

    try:
        # 1. Snapshot sanitization for in_shelter / sky_exposed / sky_light
        with pytest.raises(ValidationError):
            MinecraftSnapshot(connected=True, sky_light=True)  # type: ignore[arg-type]
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(10.0, 64.0, 20.0),
                in_shelter=False,
                sky_exposed=True,
                sky_light=15,
            )
        )
        assert plugin.snapshot.in_shelter is False
        assert plugin.snapshot.sky_exposed is True
        assert plugin.snapshot.sky_light == 15
        st = plugin.status_dict()
        assert st["in_shelter"] is False
        assert st["sky_exposed"] is True
        assert st["sky_light"] == 15

        # 2. Tree canopy (drop_y=1) & night shelter pit (in_shelter=True) must NOT record cave_entry
        plugin.apply_snapshot(
            connected_snapshot(pos=(11.0, 63.0, 21.0), sky_exposed=False, sky_light=11)
        )
        assert "cave_entry" not in plugin.brain._waypoints
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(10.0, 58.0, 20.0),
                in_shelter=True,
                reflex_modes=["sheltered"],
                sky_exposed=False,
                sky_light=0,
            )
        )
        assert "cave_entry" not in plugin.brain._waypoints

        # 3. Genuine descent into cave records surface cave_entry at [10, 64, 20]
        plugin.apply_snapshot(
            connected_snapshot(pos=(15.0, 48.0, 26.0), sky_exposed=False, sky_light=0)
        )
        assert "cave_entry" in plugin.brain._waypoints
        assert plugin.brain._waypoints["cave_entry"]["pos"] == [10, 64, 20]

        # Deep underground exploration does NOT overwrite cave_entry
        plugin.apply_snapshot(
            connected_snapshot(pos=(22.0, -12.0, 34.0), sky_exposed=False, sky_light=0)
        )
        assert plugin.brain._waypoints["cave_entry"]["pos"] == [10, 64, 20]

        # 4. Underground rare_diamond_ore & last_death associate cave_entry context
        plugin.brain.on_milestone(
            "mc_rare_find",
            {"block": "diamond_ore", "pos": [22.0, -12.0, 34.0], "dimension": "overworld"},
        )
        rare_wp = plugin.brain._waypoints["rare_diamond_ore"]
        assert rare_wp["pos"] == [22, -12, 34]
        assert rare_wp["via"] == "cave_entry"
        assert rare_wp["entry_pos"] == [10, 64, 20]

        plugin.brain.on_milestone(
            "mc_death",
            {"pos": [24.0, -12.0, 36.0], "dimension": "overworld"},
        )
        death_wp = plugin.brain._waypoints["last_death"]
        assert death_wp["via"] == "cave_entry"
        assert death_wp["entry_pos"] == [10, 64, 20]
        await asyncio.sleep(0.02)
        assert "mc_waypoints" in kv_store

        # 5. Respawn on distant surface (170m away) preserves cave_entry and surfaces it in state
        plugin.apply_snapshot(
            connected_snapshot(pos=(-160.0, 64.0, 20.0), sky_exposed=True, sky_light=15)
        )
        assert plugin.brain._waypoints["cave_entry"]["pos"] == [10, 64, 20]
        state = plugin.brain._state_payload(plugin.snapshot)
        wps = {w["name"]: w for w in state["waypoints"]}
        assert "cave_entry" in wps
        assert wps["cave_entry"]["pos"] == [10, 64, 20]
        assert wps["cave_entry"]["dist"] == pytest.approx(170.0)
        assert wps["rare_diamond_ore"]["via"] == "cave_entry"
        assert wps["rare_diamond_ore"]["entry_pos"] == [10, 64, 20]
        assert wps["last_death"]["via"] == "cave_entry"
        assert wps["last_death"]["entry_pos"] == [10, 64, 20]

        # KV reload restores cave_entry and rare_* entry_pos/via metadata
        plugin2 = make_unit_mc_plugin(clock=lambda: now[0], kv_store=kv_store, bridge_ready=False)
        try:
            await plugin2.brain.load_waypoints()
            assert plugin2.brain._waypoints["cave_entry"]["pos"] == [10, 64, 20]
            assert plugin2.brain._waypoints["rare_diamond_ore"]["entry_pos"] == [10, 64, 20]
            assert plugin2.brain._waypoints["rare_diamond_ore"]["via"] == "cave_entry"

            # 6. Safe Y-only fallback works even when JS does not send sky_exposed/sky_light
            plugin2.apply_snapshot(connected_snapshot(pos=(50.0, 66.0, -10.0)))
            plugin2.apply_snapshot(connected_snapshot(pos=(56.0, 44.0, -6.0)))
            assert plugin2.brain._waypoints["cave_entry"]["pos"] == [50, 66, -10]

            # Disconnect resets sky/shelter fields cleanly
            plugin2.apply_snapshot(
                {"connected": False, "in_shelter": True, "sky_exposed": True, "sky_light": 15}
            )
            assert plugin2.snapshot.in_shelter is False
            assert plugin2.snapshot.sky_exposed is None
            assert plugin2.snapshot.sky_light is None
        finally:
            await plugin2.close()
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_mc_goto_l0_partial_progress_zero_token_auto_continue_and_cave_sync() -> None:
    """Verify L0 goto_partial_progress advances at 0-Token via step_once() with zero stall/fail."""
    now = [9_000.0]
    dispatched: list[dict[str, Any]] = []
    gen_calls = 0
    screen_calls = 0
    step_responses = [
        {
            "ok": False,
            "accepted": True,
            "partial": True,
            "reason": "goto_partial_progress",
            "moved_blocks": 40,
            "remaining_distance": 120.0,
            "snapshot": {"pos": [40.0, 64.0, 0.0]},
        },
        {
            "ok": False,
            "accepted": True,
            "partial": True,
            "reason": "goto_partial_progress",
            "moved_blocks": 44,
            "remaining_distance": 76.0,
            "snapshot": {"pos": [84.0, 64.0, 0.0]},
        },
        {
            "ok": True,
            "accepted": True,
            "partial": False,
            "moved_blocks": 44,
            "remaining_distance": 32.0,
            "snapshot": {"pos": [128.0, 64.0, 0.0]},
        },
        {
            "ok": True,
            "accepted": True,
            "partial": False,
            "moved_blocks": 32,
            "remaining_distance": 0.0,
            "snapshot": {"pos": [160.0, 64.0, 0.0]},
        },
    ]

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        assert action == "mc.dispatch_goal"
        dispatched.append(dict(params))
        return dict(step_responses.pop(0))

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        nonlocal screen_calls
        screen_calls += 1
        return {"passed": True}

    async def fake_generate(_scene: str, _payload: dict[str, Any], **_kw: Any) -> str:
        nonlocal gen_calls
        gen_calls += 1
        return "{}"

    plugin = make_unit_mc_plugin(
        clock=lambda: now[0],
        brain_config=McBrainConfig(
            goto_segment_distance=44.0,
            goto_auto_continue_interval_seconds=2.0,
            pure_virtual_clock=True,
        ),
        bridge=fake_bridge,
        screen=fake_screen,
        generate=fake_generate,
    )
    try:
        plugin.apply_snapshot(
            connected_snapshot(
                pos=(0.0, 64.0, 0.0),
                dimension="minecraft:overworld",
                nearby_players=[],
                cave_entry_pos=(12.0, 64.0, -8.0),
            )
        )
        plugin.brain._first_cruise_pending = False
        # L0 cave_entry_pos & dimension normalization are synced automatically.
        assert plugin.snapshot.dimension == "overworld"
        assert plugin.brain._waypoints["cave_entry"]["pos"] == [12, 64, -8]

        # First hop initiated by L2 decision receives honest L0 goto_partial_progress (ok=False).
        await plugin.brain._apply_decision(
            McBrainDecision(action="goto", x=160, y=64, z=0, reason="远征基地"),
            snap=plugin.snapshot,
            speaking_player="",
            trigger="cruise",
            input_summary="cruise",
        )
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain._goto_relay is not None
        assert plugin.brain._goto_relay["stalls"] == 0
        assert plugin.brain._goto_relay["auto_continue"] is True
        assert plugin.snapshot.pos == (40.0, 64.0, 0.0)

        # Remaining 3 hops complete at 0-Token via deterministic step_once() + virtual clock.
        for _ in range(3):
            now[0] += 2.5
            trig = await plugin.brain.step_once()
            assert trig == "cruise"

        assert screen_calls == 0
        assert gen_calls == 0
        assert plugin.brain._goto_relay is None
        assert plugin.snapshot.pos == (160.0, 64.0, 0.0)
        assert plugin.brain._consecutive_failures == 0
        assert plugin.brain.recent_turns[-1]["outcome"] == "goto:(160,64,0)"
    finally:
        await plugin.close()
