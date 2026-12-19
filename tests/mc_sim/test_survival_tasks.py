"""Unscripted survival acceptance through real Surf decisions and the local Node bridge."""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from plugins.minecraft.plugin_main import MinecraftPlugin
from tests.helpers.mc_play_brain import DEFAULT_WS_URL, DirectWsBridgeTransport

from .campaign_runner import SimVirtualClock, fast_brain_config
from .sim_bridge import (
    NoExternalNetworkGuard,
    SimServerProcess,
    SimWorldController,
    sim_server_unavailable_reason,
)


@pytest.fixture(scope="module")
def server() -> Iterator[SimServerProcess]:
    if reason := sim_server_unavailable_reason():
        pytest.skip(reason)
    srv = SimServerProcess()
    srv.start_sync()
    try:
        yield srv
    finally:
        srv.close_sync()


@dataclass
class _Session:
    ctrl: SimWorldController
    plugin: MinecraftPlugin
    clk: SimVirtualClock
    tried_model: list[str] = field(default_factory=list)

    async def tick(self, ticks: int = 2) -> dict[str, Any]:
        await self.ctrl.step_ticks(ticks)
        self.clk.advance(max(6.5, ticks / 20))
        await self.plugin.sync_status()
        assert await self.plugin.brain.step_once() in {"cruise", "milestone_event", "idle"}
        return (await self.ctrl.inspect_world())["state"]


@asynccontextmanager
async def _session(
    server: SimServerProcess, *, paced: bool = False, **scene: Any
) -> AsyncIterator[_Session]:
    with NoExternalNetworkGuard() as guard:
        ctrl = SimWorldController(server.control_url)
        ws = DirectWsBridgeTransport(server.bridge_ws_url, token=server.token)
        clk = SimVirtualClock()
        plugin = MinecraftPlugin(
            ws_url=DEFAULT_WS_URL,
            token="local-survival-only",
            enable_brain=True,
            clock=clk,
            bridge_transport=ws,
            brain_config=fast_brain_config(pure_virtual_clock=True),
        )
        ws.on_event = plugin._on_node_event
        session = _Session(ctrl, plugin, clk)

        async def no_budget(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            session.tried_model.append(plugin.brain._last_reason)
            return {"available": False, "hard_stop": True}

        plugin.client.ai_budget_check = no_budget  # type: ignore[method-assign]
        try:
            # Keep fast CI independent of wall time. The optional slower run
            # restores the weapon's own cooldown and a 200 x 50 ms furnace.
            if paced:
                scene.update(
                    smeltTickMs=50, cookTicksPerItem=200, digDurationMs=180, stepDelayMs=12
                )
                plugin.session_intent = "安全建营地并推进铁器"
                plugin.planner_session = True
            await ctrl.load_scenario(
                {"items": [], "timeOfDay": 500, **scene},
                runtime_timings={"huntAttackCooldownMs": 0} if paced else None,
            )
            await ws.start()
            await plugin.sync_status()
            yield session
            assert not guard.blocked_urls
        finally:
            await plugin.close()
            await ws.close()
            await ctrl.close()


async def test_single_log_after_ascent_is_saved_for_sticks(server: SimServerProcess) -> None:
    """A full vein hides the table from a mixed scan. Logging takes it out of range."""
    blocks = [
        {"name": "coal_ore", "x": x, "y": 61, "z": z} for x in range(-4, 5) for z in range(-3, 4)
    ]
    blocks.extend(
        [
            {"name": "crafting_table", "x": 9, "y": 64, "z": 0},
            {"name": "oak_log", "x": -20, "y": 64, "z": 0},
            {"name": "oak_leaves", "x": -20, "y": 65, "z": 0},
        ]
    )
    bag = {"cobblestone": 128, "oak_planks": 1, "torch": 3, "bread": 3, "stone_sword": 1}
    items = [{"name": name, "count": count} for name, count in bag.items()]
    async with _session(server, preset="empty", blocks=blocks, items=items) as sim:
        sim.plugin.session_intent = "完善营地"
        sim.plugin.planner_session = True
        assert "crafting_table" in sim.plugin.snapshot.nearby_resources
        for _ in range(6):
            state = await sim.tick()
            inv = state["bot"]["inventoryCounts"]
            assert not inv.get("crafting_table")
            if inv.get("stone_pickaxe"):
                break
        assert inv.get("stone_pickaxe") == 1
        assert inv.get("oak_planks") == 3 and inv.get("stick") == 2
        assert not sim.tried_model
        assert not state["invariants"]["metrics"]["protectedBlocksBroken"]


@pytest.mark.parametrize("seed", [11, 42, 73, 108])
async def test_survive_three_days_without_a_model(server: SimServerProcess, seed: int) -> None:
    """No synthetic policy, inventory gifts, operator goals, death suppression or model calls."""
    paced = os.environ.get("MC_SIM_PACED") == "1"
    async with _session(server, preset="procedural_survival", seed=seed, paced=paced) as sim:
        plugin, ctrl, tick = sim.plugin, sim.ctrl, sim.tick
        brain = plugin.brain
        for _ in range(48 if paced else 32):
            st = await tick()
            if (
                st["bot"]["inventoryCounts"].get("iron_pickaxe")
                and plugin.snapshot.equipment["off_hand"] == "shield"
                and plugin.snapshot.equipment["chest"] == "iron_chestplate"
                and "home" in brain._waypoints
                and any(st["chests"].values())
            ):
                break
        assert st["bot"]["inventoryCounts"].get("iron_pickaxe"), brain.action_log
        assert plugin.snapshot.equipment["off_hand"] == "shield"
        assert plugin.snapshot.equipment["chest"] == "iron_chestplate"
        assert any(st["chests"].values())
        assert (plugin.snapshot.safe_food_count or 0) >= 4
        assert not sim.tried_model, brain.action_log
        assert bool(plugin.session_intent) == paced
        anchor = brain._objective.anchor
        assert anchor
        for key in ("home", "workbench", "chest", "furnace"):
            assert math.dist(brain._waypoints[key]["pos"], anchor) <= 8

        # Run every daytime physics tick. The simulated bed advances the night.
        # Force hunger and damage once per day because the harness has no idle exhaustion.
        for _ in range(3):
            await ctrl.set_vitals(health=12, food=13)
            for _ in range(25):
                st = await tick(12)
                if st["bot"]["health"] >= 18 and st["bot"]["food"] >= 16:
                    break
                await asyncio.sleep(0.025)
            assert st["bot"]["health"] >= 18 and st["bot"]["food"] >= 16, brain.action_log
            before = st["day"]
            st = await tick(max(1, 14_000 - st["timeOfDay"]))
            assert st["day"] == before + 1, (brain.action_log, st["timeOfDay"])
            assert st["phase"] in ("sunrise", "day")
            assert st["invariants"]["error_count"] == 0
            metrics = st["invariants"]["metrics"]
            assert metrics["deaths"] == 0
            assert metrics["protectedBlocksBroken"] == 0
            assert metrics["toxicFoodsEaten"] == 0
            if paced:
                assert st["invariants"]["violation_count"] == 0, st["invariants"]["violations"]
        assert st["day"] >= 3


async def test_real_death_during_acquire_respawn_and_return_to_workbench(
    server: SimServerProcess,
) -> None:
    """Use the simulator's actual death, item loss, respawn, and A* path home."""
    async with _session(
        server, preset="plains_forest", botPos=[15.5, 64, -3.5], digDurationMs=250
    ) as sim:
        brain = sim.plugin.brain
        for _ in range(5):
            st = await sim.tick()
            if "workbench" in brain._waypoints:
                break
        anchor = brain._objective.anchor
        assert anchor and "workbench" in brain._waypoints and "home" not in brain._waypoints
        first = st["invariants"]["metrics"]
        live_step = asyncio.create_task(sim.tick())
        try:
            async with asyncio.timeout(10):
                while not live_step.done():
                    st = (await sim.ctrl.inspect_world())["state"]
                    if st["invariants"]["metrics"]["blocksDug"] > first["blocksDug"]:
                        break
                    await asyncio.sleep(0.02)
            assert not live_step.done()
            assert brain._objective.target == "acquire:stone_pickaxe"
            await sim.ctrl.damage_bot(99, unblockable=True)
        finally:
            await live_step
        await sim.plugin.sync_status()
        assert brain._death_epoch == 1
        assert brain._objective.recovering
        assert brain._objective.suspended == "acquire:stone_pickaxe"
        spawn = sim.plugin.snapshot.pos
        assert spawn and math.dist(spawn, anchor) > 12
        assert not sim.plugin.snapshot.inventory_counts
        assert not any("acquired:stone_pickaxe" in t["outcome"] for t in brain.recent_turns)
        assert await brain.step_once("milestone_event") == "milestone_event"
        assert brain._death_epoch == 1
        st = await sim.tick()
        assert brain._objective.phase == "recover"
        assert sim.plugin.snapshot.pos and math.dist(sim.plugin.snapshot.pos, anchor) <= 4
        assert st["invariants"]["metrics"]["pathSteps"] >= first["pathSteps"] + 10
        for _ in range(4):
            st = await sim.tick()
            if st["bot"]["inventoryCounts"].get("stone_pickaxe"):
                break
        assert st["bot"]["inventoryCounts"].get("stone_pickaxe")
        assert not brain._objective.recovering and not brain._objective.suspended
        assert st["invariants"]["metrics"]["deaths"] == 1
        assert not st["invariants"]["error_count"]
        assert not sim.tried_model


async def test_real_critical_health_recovery_with_no_carried_food(server: SimServerProcess) -> None:
    async with _session(server, preset="plains_forest", health=0.2, food=15) as sim:
        await sim.ctrl.set_vitals(health=0.2, food=15)
        for _ in range(25):
            st = await sim.tick(12)
            if st["bot"]["health"] >= 12:
                break
            await asyncio.sleep(0.025)
        assert st["bot"]["health"] >= 12, sim.plugin.brain.action_log
        assert st["invariants"]["metrics"]["deaths"] == 0
        assert st["invariants"]["metrics"]["toxicFoodsEaten"] == 0
        assert not st["invariants"]["error_count"]
        assert not sim.tried_model


async def test_pending_meal_wins_over_new_recipes_and_a_nearer_furnace(
    server: SimServerProcess,
) -> None:
    async with _session(
        server,
        preset="plains_forest",
        items=[{"name": "mutton", "count": 6}, {"name": "coal", "count": 1}],
        blocks=[{"x": 3, "y": 64, "z": 0, "name": "furnace"}],
        autoTickFurnaceOnPoll=False,
        cookTicksPerItem=200,
    ) as sim:
        # Partition the work across two RPCs. The brain only receives the
        # current world snapshot, as after a plugin restart.
        first = await sim.plugin._call_bridge(
            "mc.dispatch_goal",
            {
                "action_type": "acquire",
                "item_name": "cooked_mutton",
                "count": 6,
                "timeout_ms": 2500,
            },
        )
        assert first["outcome"] == "progressed" and not first["ok"], first
        await sim.ctrl.set_block(1, 64, 0, "furnace", protected_block=True)
        await sim.ctrl.step_ticks(1200)
        await sim.plugin.sync_status()
        pending = sim.plugin.snapshot.pending_smelt
        assert pending and pending.item_name == "mutton" and pending.count == 6
        assert pending.pos == (3, 64, 0)
        st = await sim.tick()
        assert st["bot"]["inventoryCounts"].get("cooked_mutton") == 6
        assert sim.plugin.snapshot.pending_smelt is None
        assert sim.plugin.brain.recent_turns[-1]["action"] == "smelt"
        assert st["invariants"]["metrics"]["blocksDug"] == 0
        assert st["invariants"]["error_count"] == 0
        assert not sim.tried_model


async def test_empty_night_spawn_seals_and_survives_without_bed_skip(
    server: SimServerProcess,
) -> None:
    async with _session(server, preset="plains_forest", timeOfDay=13_500) as sim:
        brain = sim.plugin.brain
        assert not sim.plugin.snapshot.inventory_counts
        assert not sim.plugin.snapshot.nearby_bed_pos
        await sim.tick()
        assert sim.plugin.snapshot.inventory_counts.get("dirt", 0) >= 1
        st = await sim.tick()
        assert sim.plugin.snapshot.in_shelter, brain.action_log
        assert st["phase"] == "night"
        sealed_pos = sim.plugin.snapshot.pos
        assert sealed_pos and sealed_pos[1] < 64
        # Step the full night in the world, leaving both task and reflexes live.
        for _ in range(4):
            st = await sim.tick(2100)
            assert sim.plugin.snapshot.in_shelter
            assert sim.plugin.snapshot.pos == sealed_pos
            assert not st["invariants"]["metrics"]["deaths"]
        await sim.ctrl.step_ticks(25_000 - st["timeOfDay"])
        for _ in range(10):
            st = await sim.tick(3)
            if not sim.plugin.snapshot.in_shelter and sim.plugin.snapshot.sky_exposed:
                break
            await asyncio.sleep(0.03)
        assert st["day"] == 1 and st["phase"] in ("day", "sunrise")
        assert not sim.plugin.snapshot.in_shelter
        assert sim.plugin.snapshot.sky_exposed
        assert st["invariants"]["metrics"]["protectedBlocksBroken"] == 0
        assert st["invariants"]["metrics"]["deaths"] == 0
        assert not st["invariants"]["error_count"]
        assert not sim.tried_model


async def test_sunrise_with_a_hostile_on_the_roof_stays_sealed(server: SimServerProcess) -> None:
    async with _session(
        server, preset="plains_forest", timeOfDay=21500, items=[{"name": "dirt", "count": 1}]
    ) as sim:
        await sim.tick()
        assert sim.plugin.snapshot.in_shelter
        sealed = sim.plugin.snapshot.pos
        assert sealed and sealed[1] <= 61
        await sim.ctrl.spawn_mob("zombie", [sealed[0], 64, sealed[2]])
        # Both the client reflex and the automatic decision loop get multiple
        # chances to leave. A clock change alone must never authorize unsealing.
        await sim.ctrl.step_ticks(3500)
        for _ in range(4):
            st = await sim.tick(4)
            await asyncio.sleep(0.04)
            assert sim.plugin.snapshot.in_shelter
            assert sim.plugin.snapshot.pos == sealed
        assert st["phase"] == "day"
        assert st["invariants"]["metrics"]["deaths"] == 0
        assert not st["invariants"]["error_count"]


async def test_critical_creeper_escape_shelter_and_dawn_meal(server: SimServerProcess) -> None:
    """Combine two live failure modes with no starting food, bed, tools or external help."""
    async with _session(server, preset="plains_forest", timeOfDay=13_500, seed=42) as sim:
        await sim.ctrl.set_vitals(health=1.4, food=15)
        start = sim.plugin.snapshot.pos
        assert start and not sim.plugin.snapshot.inventory_counts
        threat = [start[0] + 5, 64, start[2]]
        await sim.ctrl.spawn_mob("creeper", threat)
        for _ in range(24):
            st = await sim.tick(5)
            snap = sim.plugin.snapshot
            assert snap.health >= 1.4
            if snap.in_shelter:
                break
            await asyncio.sleep(0.08)
        assert snap.in_shelter and snap.pos and snap.pos[1] < start[1], sim.plugin.brain.action_log
        assert math.hypot(snap.pos[0] - threat[0], snap.pos[2] - threat[2]) > 10
        assert st["phase"] == "night"
        # Let the original threat stay in the world while the bot emerges
        # and forages. No injected food, healing, death reset or forced goal.
        await sim.ctrl.step_ticks(25_000 - st["timeOfDay"])
        for _ in range(32):
            st = await sim.tick(10)
            if st["bot"]["health"] >= 12:
                break
            await asyncio.sleep(0.05)
        assert st["day"] == 1
        assert not sim.plugin.snapshot.in_shelter
        assert st["bot"]["health"] >= 12, sim.plugin.brain.action_log
        metrics = st["invariants"]["metrics"]
        assert metrics["deaths"] == metrics["creeperExplosions"] == metrics["creeperMeleeHits"] == 0
        assert metrics["protectedBlocksBroken"] == metrics["toxicFoodsEaten"] == 0
        assert not st["invariants"]["error_count"]
