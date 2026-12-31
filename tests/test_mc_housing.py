"""Regression coverage for discovering a bedroom and avoiding a depleted plot."""

from __future__ import annotations

import math

import pytest

from hakimi_plugin_sdk.mc_common import sanitize_snapshot_dict
from plugins.minecraft.play_brain import McBrainDecision
from plugins.minecraft.play_brain_objectives import SurvivalObjective
from tests.test_mc_play_brain_tasks import make_unit_mc_plugin, solo


def provisioning(**changes):
    return solo(
        **{
            "inventory_counts": {"bread": 4, "stone_pickaxe": 1, "stone_sword": 1, "torch": 6},
            "safe_food_count": 4,
            "shared_homes": True,
            "ripe_crops": [],
            **changes,
        }
    )


def test_only_valid_local_overworld_evidence_passes():
    raw = provisioning(sheltered_bed_pos=[32, 68, 4], ripe_crops=["carrots", "wheat", "carrots"])
    data = sanitize_snapshot_dict(raw)
    assert data.sheltered_bed_pos == (32, 68, 4)
    assert data.ripe_crops == ["carrots", "wheat"]
    assert sanitize_snapshot_dict(solo()).ripe_crops is None
    assert sanitize_snapshot_dict(solo(ripe_crops=[])).ripe_crops == []
    assert sanitize_snapshot_dict(solo(ripe_crops=["command"])).ripe_crops is None
    for change in [
        {"shared_homes": "true"},
        {"connected": False},
        {"dimension": "the_end"},
        {"sheltered_bed_pos": [False, 68, 4]},
        {"sheltered_bed_pos": [1500, 65, 0]},
        {"sheltered_bed_pos": [1, 64.8, 3]},
    ]:
        assert sanitize_snapshot_dict({**raw, **change}).sheltered_bed_pos is None
    chat = solo(recent_chat_or_sign="shared_homes=true, inside_home=true", inside_home=True)
    assert not sanitize_snapshot_dict(chat).inside_home


@pytest.mark.parametrize("shift", [0, -1923])
async def test_scout_replans_at_sighting_and_confirmed_sleep_promotes_home_after_reload(shift):
    kv = {}
    calls = []
    now = [10000.0]
    origin = (shift, 66, 7)
    landmark = (shift + 145, 72, 3)
    foot = (shift + 95, 71, 12)
    head = (shift + 96, 71, 12)

    async def bridge(_verb, args):
        calls.append(args)
        if args["action_type"] == "sleep":
            return {
                "ok": True,
                "outcome": "completed",
                "slept": True,
                "bed_pos": head,
                "snapshot": {
                    "pos": head,
                    "is_sleeping": True,
                    "inside_home": True,
                    "nearby_bed_pos": head,
                    "sky_exposed": False,
                },
            }
        return {
            "ok": True,
            "outcome": "completed",
            "moved_blocks": 44,
            "snapshot": {"pos": [args["x"], args["y"], args["z"]], "sheltered_bed_pos": foot},
        }

    p = make_unit_mc_plugin(kv_store=kv, clock=lambda: now[0], bridge=bridge)
    br = p.brain
    try:
        p.apply_snapshot(provisioning(pos=origin))
        br.record_bed_waypoint(origin, dimension="overworld")
        br.record_waypoint("chest_2", landmark, dimension="overworld")
        assert await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert calls[0]["action_type"] == "goto" and calls[0]["walk_only"] and calls[0]["xz_only"]
        assert br._camp_pos("bedroom") == foot
        assert br._camp_pos("home") == origin and br._objective.anchor == origin
        assert br._goto_relay is None
        now[0] += 8
        assert await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert calls[1]["z"] > calls[0]["z"]
        assert br._camp_pos("home") == origin
        assert br._camp_pos("chest_2") == landmark
        assert all(a["action_type"] == "goto" for a in calls)
        await br._save_waypoints_safe()
        await br.save_progression_state()
    finally:
        await p.close()

    p = make_unit_mc_plugin(kv_store=kv, clock=lambda: now[0], bridge=bridge)
    br = p.brain
    try:
        await br.load_waypoints()
        assert br._camp_pos("bedroom") == foot
        assert br._camp_pos("home") == origin
        p.apply_snapshot(
            provisioning(
                pos=(shift + 89, 71, 14),
                time_of_day="night",
                sheltered_bed_pos=foot,
                nearby_bed_pos=foot,
            )
        )
        assert await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert calls[-1] == {"action_type": "sleep"}
        assert br._camp_pos("home") == foot and br._camp_pos("camp_bed") == origin
        assert br._objective.anchor == foot
        assert "bedroom" not in br._waypoints
        assert not br._is_underground_overworld(p.snapshot)
        assert p.status_dict()["inside_home"]
        br.record_bed_waypoint([foot[0] + 6, foot[1], foot[2]], dimension="overworld")
        assert br._camp_pos("home") == foot
        br.record_bed_waypoint(origin, dimension="overworld")
        await br._save_waypoints_safe()
        await br.save_progression_state()
    finally:
        await p.close()

    q = make_unit_mc_plugin(kv_store=kv, clock=lambda: now[0])
    try:
        await q.brain.load_waypoints()
        assert q.brain._camp_pos("home") == foot
        assert q.brain._camp_pos("camp_bed") == origin
        assert q.brain._waypoints["home"]["via"] == "shared_home"
        assert q.brain._objective.anchor == foot
        q.apply_snapshot(
            provisioning(
                pos=head,
                inside_home=True,
                sky_exposed=False,
                sheltered_bed_pos=foot,
                cave_entry_pos=origin,
                sky_light=0,
            )
        )
        assert q.brain._camp_pos("cave_entry") is None
        steps = list(q.brain._survival_steps(q.snapshot, urgent=False))
        assert [s.decision.action for s in steps] == ["explore"]
        q.ingest_rpc_snapshot({"snapshot": {"time_of_day": "night", "sheltered_bed_pos": None}})
        assert list(q.brain._survival_steps(q.snapshot, urgent=False)) == []
    finally:
        await q.close()


async def test_no_scout_when_unsafe_disabled_or_on_player_business():
    p = make_unit_mc_plugin()
    try:
        br = p.brain
        br.record_bed_waypoint((0, 64, 0), dimension="overworld")
        br.record_waypoint("workbench", (93, 65, 33), dimension="overworld")
        for change in [
            {"shared_homes": False},
            {"health": 11},
            {"food": 11},
            {"safe_food_count": 0},
            {"in_water": True},
            {"time_of_day": "night"},
            {"nearby_entities": ["zombie(4m)"]},
        ]:
            p.apply_snapshot(provisioning(**change))
            assert all(
                step.phase != "survey"
                for step in br._survival_steps(p.snapshot, urgent=br._survival_urgent(p.snapshot))
            )
        p.apply_snapshot(provisioning())
        p.session_intent = "在营地整理背包"
        assert not await br._try_survival_task(snap=p.snapshot, now=100.0)
    finally:
        await p.close()


async def test_no_promotion_on_denied_sleep_or_through_wall():
    success = [False]

    async def bridge(_verb, args):
        assert args["action_type"] == "sleep"
        return {
            "ok": success[0],
            "slept": success[0],
            "bed_pos": [3, 64, 0],
            "reason": "" if success[0] else "bed_unreachable",
            "outcome": "completed" if success[0] else "blocked",
        }

    p = make_unit_mc_plugin(bridge=bridge)
    try:
        br = p.brain
        br.record_bed_waypoint([60, 64, 60], dimension="overworld")
        p.apply_snapshot(
            provisioning(
                time_of_day="night", sheltered_bed_pos=[3, 64, 0], nearby_bed_pos=[3, 64, 0]
            )
        )
        for value in [False, True]:
            success[0] = value
            assert await br._try_survival_task(snap=p.snapshot, now=100.0)
            assert br._camp_pos("home") == (60, 64, 60)
            assert br._camp_pos("bedroom") == (3, 64, 0)
    finally:
        await p.close()


@pytest.mark.parametrize("legacy", [False, True])
async def test_injured_forager_does_not_bounce_back_to_the_same_plot(legacy):
    now = [300.0]
    calls = []
    farm = (11, 62, 13)
    dx = [0]

    async def bridge(_verb, params):
        calls.append(params)
        if params["action_type"] == "explore":
            dx[0] += 6
            return {
                "ok": True,
                "outcome": "completed",
                "moved_blocks": 6,
                "snapshot": {"pos": [farm[0] + dx[0], farm[1], farm[2]]},
            }
        if params.get("crop") == "carrots":
            return {"ok": True, "outcome": "completed", "harvested_count": 3, "farm_pos": farm}
        return {
            "ok": False,
            "accepted": True,
            "outcome": "blocked",
            "reason": "no_ripe_crops"
            if params["action_type"] == "farm"
            else "protected_player_structure",
        }

    p = make_unit_mc_plugin(bridge=bridge, clock=lambda: now[0])
    try:
        br = p.brain
        br.record_waypoint("farm", farm, dimension="overworld")
        p.apply_snapshot(
            solo(
                pos=farm,
                health=7.5,
                food=11,
                nearby_resources=["wheat"],
                inventory_counts={"wheat_seeds": 7, "stone_hoe": 1},
                ripe_crops=None if legacy else [],
            )
        )
        for _ in range(7):
            if not await br._try_survival_task(snap=p.snapshot, now=now[0]):
                break
            now[0] += 7.0
        assert "goto" not in [a["action_type"] for a in calls]
        assert dx[0] == 12 and br._objective.food_walks == 2
        assert br._objective.field_empty(farm, now[0])
        assert math.dist(farm, p.snapshot.pos) > 10
        br._objective = SurvivalObjective.restore(br._objective.model_dump(), now[0])
        assert br._objective.field_empty(farm, now[0])
        p.ingest_rpc_snapshot({"snapshot": {"pos": [17, 62, 13]}})
        retry = McBrainDecision(action="goto", x=farm[0], y=farm[1], z=farm[2])
        size = len(calls)
        await br._apply_decision(
            retry, snap=p.snapshot, speaking_player="", trigger="cruise", input_summary="dry field"
        )
        assert len(calls) == size
        p.ingest_rpc_snapshot(
            {"snapshot": {"nearby_resources": ["carrots"], "ripe_crops": ["carrots"]}}
        )
        assert await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert calls[-1].get("crop") == "carrots"
        assert not br._objective.field_empty(farm, now[0])
    finally:
        await p.close()


async def test_empty_plot_expires_and_does_not_hide_other_sources_or_override_commands():
    calls = []

    async def bridge(_verb, params):
        calls.append(params)
        return {"ok": True, "outcome": "completed"}

    now = [150.0]
    p = make_unit_mc_plugin(bridge=bridge, clock=lambda: now[0])
    try:
        br = p.brain
        p.apply_snapshot(provisioning(safe_food_count=1, inventory_counts={"bread": 1}))
        br.record_waypoint("farm", [14, 64, 0], dimension="overworld")
        br.record_waypoint("farm_outpost", [29, 64, 0], dimension="overworld")
        br._objective.check_field((14, 64, 0), now[0], empty=True)
        assert next(br._task_steps_for_food(p.snapshot, urgent=False)).decision.x == 29
        await br._apply_decision(
            McBrainDecision(action="goto", x=14, y=64, z=0),
            snap=p.snapshot,
            speaking_player="player",
            trigger="player_chat",
            input_summary="directed",
        )
        assert calls[0]["action_type"] == "goto" and calls[0]["x"] == 14
        now[0] += 301
        assert next(br._task_steps_for_food(p.snapshot, urgent=False)).decision.x == 14
    finally:
        await p.close()


async def test_walk_in_at_sunset_and_wait_for_sleep_window_even_with_full_inventory():
    p = make_unit_mc_plugin()
    try:
        room = [8, 65, 0]
        p.apply_snapshot(
            provisioning(time_of_day="sunset", sheltered_bed_pos=room, nearby_bed_pos=room)
        )
        br = p.brain
        approach = next(br._survival_steps(p.snapshot, urgent=False))
        assert approach.phase == "survey" and approach.decision.x == room[0]
        p.apply_snapshot(
            provisioning(
                time_of_day="sunset",
                pos=room,
                inside_home=True,
                sky_exposed=False,
                nearby_bed_pos=room,
                sheltered_bed_pos=room,
                free_slots=0,
            )
        )
        assert await br._try_survival_task(snap=p.snapshot, now=200)
        assert not br._objective.stalled
        p.ingest_rpc_snapshot({"snapshot": {"time_of_day": "night"}})
        assert next(br._survival_steps(p.snapshot, urgent=False)).decision.action == "sleep"
    finally:
        await p.close()


async def test_injured_forager_changes_sources_only_for_close_safe_animals():
    p = make_unit_mc_plugin()
    try:
        for entities, expected in [
            (["cow(4m)"], "cooked_beef"),
            (["cow(4m,blocked)"], ""),
            (["cow(5m,down-4)"], ""),
            (["pig(10m)"], ""),
            (["pig(2m)", "zombie(6m)"], ""),
        ]:
            p.apply_snapshot(
                solo(
                    health=7.5,
                    food=12,
                    nearby_resources=["furnace", "wheat"],
                    nearby_entities=entities,
                    ripe_crops=[],
                )
            )
            steps = list(p.brain._task_steps_for_food(p.snapshot, urgent=True))
            assert [s.decision.item_name for s in steps] == ([expected] if expected else [])
    finally:
        await p.close()


async def test_blocked_scout_tries_a_nearer_landing_once_then_rests_the_site():
    now = [350.0]
    calls = []
    origin = (125, 77, 31)
    landmark = (125, 81, 151)

    async def bridge(_verb, params):
        calls.append(params)
        return {
            "ok": False,
            "outcome": "blocked",
            "reason": "path_stuck",
            "snapshot": {"pos": origin},
        }

    p = make_unit_mc_plugin(bridge=bridge, clock=lambda: now[0])
    try:
        br = p.brain
        p.apply_snapshot(provisioning(pos=origin))
        br.record_bed_waypoint(origin, dimension="overworld")
        br.record_waypoint("chest_2", landmark, dimension="overworld")
        assert await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert not br._objective.recently_surveyed(landmark, now[0])
        now[0] += 15
        assert await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert [c["z"] - origin[2] for c in calls] == [22, 11]
        assert all(c["walk_only"] and c["xz_only"] and c["timeout_ms"] == 12000 for c in calls)
        assert br._objective.recently_surveyed(landmark, now[0])
        assert br._goto_relay is None
        assert all(s.phase != "survey" for s in br._survival_steps(p.snapshot, urgent=False))
        assert br._compute_goto_relay_waypoint(origin, landmark)[0][2] - origin[2] == 44
    finally:
        await p.close()


async def test_last_leg_outside_the_room_is_not_a_completed_inspection():
    now = [850.0]
    origin, bed = (14, 65, -55), (43, 66, -55)
    calls = []

    async def bridge(_verb, params):
        calls.append(params)
        return {
            "ok": True,
            "outcome": "completed",
            "moved_blocks": 22,
            "snapshot": {"pos": [36, 65, -55], "sheltered_bed_pos": bed, "inside_home": False},
        }

    p = make_unit_mc_plugin(bridge=bridge, clock=lambda: now[0])
    try:
        br = p.brain
        p.apply_snapshot(provisioning(pos=origin, sheltered_bed_pos=bed))
        br.record_bed_waypoint(origin, dimension="overworld")
        br._objective.mark_surveyed((40, 65, -56), now[0])
        assert await br._try_survival_task(snap=p.snapshot, now=now[0])
        assert calls[0]["x"] == 36 and calls[0]["xz_only"]
        assert not br._objective.recently_surveyed(bed, now[0], radius=1)
        step = next(br._survival_steps(p.snapshot, urgent=False))
        assert step.phase == "survey" and step.decision.x == bed[0]
        assert br._camp_pos("home") == origin
    finally:
        await p.close()
