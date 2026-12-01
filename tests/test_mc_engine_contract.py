"""Regression tests for MC engine/slot/admin/domain-bridge contract alignment."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.life_engine import LifeEngine
from hakimi.life_world_admin import _collect_mc_agent_status
from hakimi.modules.adapters import Sender
from hakimi.modules.mc_node import MinecraftNodeAdapter
from hakimi.modules.minecraft_slot import MinecraftSlotModule
from hakimi.plugin_bus import PluginBus
from hakimi.plugin_bus.domain_bridge import _MC_DISPATCH_GOAL_RPC_TIMEOUT
from hakimi.service import Service, _build_resonance_topic_key
from hakimi.world_experience import MC_ONLINE_TASKS, MC_TASKS, NON_MILESTONE_MC_ACTIONS
from hakimi.world_state import WorldStateManager
from tests.fakes import FakeBili, FakeGateway
from tests.test_admin import TOKEN
from tests.test_v20_life_engine import LifeGateway, Wire
from tests.test_v20_p4_cross_module_mc import FakeNodeTransport

ZONE = ZoneInfo("Asia/Shanghai")


def _stamp(hour: int, minute: int = 0) -> float:
    return datetime(2026, 11, 20, hour, minute, tzinfo=ZONE).timestamp()


async def test_mc_snapshot_preserves_high_focus_across_all_l0_tasks_and_session_exit(
    settings, store
):
    now = _stamp(14, 0)
    node = FakeNodeTransport(is_connected=True)
    async with httpx.AsyncClient() as http:
        svc = Service(
            settings,
            store,
            LifeGateway(),
            FakeBili(),
            Sender(settings, http, Wire()),
            node_transport=node,
        )
        svc.world_state.clock = lambda: now
        svc.life_engine = LifeEngine(svc, clock=lambda: now)
        await svc.world_state.initialize()
        await svc.proactive.initialize()
        await svc.life_engine.initialize()

        mc_mod = svc.modules.get("minecraft")
        assert isinstance(mc_mod, MinecraftSlotModule)
        assert mc_mod.session_exit_action == "mc.disconnect"

        expected_all = {
            "goto",
            "explore",
            "mine",
            "gather",
            "follow",
            "craft",
            "smelt",
            "acquire",
            "hunt",
            "sleep",
            "chest",
            "place",
            "give",
            "shelter",
            "drop_junk",
            "attack",
            "farm",
            "interact",
            "guard",
            "evade",
            "observe",
            "look_signs",
            "companion",
            "online",
        }
        assert expected_all <= MC_TASKS
        assert MC_ONLINE_TASKS == frozenset({"online", "companion"})
        assert MC_ONLINE_TASKS <= MC_TASKS

        x = svc.world_state.experience
        for task in sorted(expected_all - MC_ONLINE_TASKS):
            now += 1
            await x.mc_snapshot(task, now)
            assert svc.world_state.current.current_module == "minecraft", task
            assert svc.world_state.current.focus_level == "HIGH", task
            assert svc.world_state.current.mood == "focused", task
            assert svc.world_state.proactive_suspended() is True, task
            assert (await x.view(now))["actual"]["state"] == "mc_work", task
            active_exit = svc.life_engine.active_session_exit()
            assert active_exit is not None, task
            assert active_exit[0] is mc_mod
            assert active_exit[1].name == "mc.disconnect"

        for online_task in ("online", "companion"):
            now += 1
            await x.mc_snapshot(online_task, now)
            assert svc.world_state.current.current_module == "minecraft"
            assert svc.world_state.current.focus_level == "MEDIUM"
            assert svc.world_state.current.mood == "playful"
            assert svc.world_state.proactive_suspended() is False
            assert (await x.view(now))["actual"]["state"] == "mc_play"
            active_exit = svc.life_engine.active_session_exit()
            assert active_exit is not None and active_exit[1].name == "mc.disconnect"

        now += 1
        await x.mc_snapshot("", now, disconnected=True)
        assert svc.world_state.current.current_module == "idle"
        assert svc.world_state.current.focus_level == "LOW"
        assert svc.life_engine.active_session_exit() is None


async def test_non_milestone_mc_actions_suppress_news_and_interest_topic(settings, store, message):
    now = _stamp(15, 0)
    world = WorldStateManager(settings, store, clock=lambda: now)
    await world.initialize()
    await world.update_state(energy=75, boredom=42)
    x = world.experience

    routine_actions = (
        "chat",
        "observe",
        "goto",
        "follow",
        "shelter",
        "chest",
        "place",
        "drop_junk",
        "farm",
        "interact",
        "evade",
    )
    assert set(routine_actions) <= NON_MILESTONE_MC_ACTIONS

    for action_type in routine_actions:
        await world.publish_event(
            "minecraft",
            "mc_goal_completed",
            {"action_type": action_type, "summary": f"日常动作:{action_type}"},
            business_key=f"routine-{action_type}",
        )
    assert world.current.boredom == 42
    assert world.current.mood != "pleased"
    assert await x.news(message, now) == []
    assert (await x.preferences(now))["interest_lingering"] == ""

    # Notable milestones still register news and update interest_topic.
    for action_type, summary in (
        ("craft", "合成钻石镐 x1"),
        ("attack", "击杀烈焰人"),
        ("smelt", "烧炼铁锭 x4"),
    ):
        await world.publish_event(
            "minecraft",
            "mc_goal_completed",
            {"action_type": action_type, "summary": summary},
            business_key=f"milestone-{action_type}",
        )
    news_titles = {item["title"] for item in await x.news(message, now, limit=10)}
    assert {"合成钻石镐 x1", "击杀烈焰人", "烧炼铁锭 x4"} <= news_titles
    assert "烧炼铁锭" in (await x.preferences(now))["interest_lingering"]


def test_build_resonance_topic_key_distinguishes_mc_targets():
    craft_pick = _build_resonance_topic_key(
        "minecraft",
        "mc_goal_completed",
        {"action_type": "craft", "item_name": "minecraft:iron_pickaxe"},
        "合成铁镐",
    )
    craft_shield = _build_resonance_topic_key(
        "minecraft",
        "mc_goal_completed",
        {"action_type": "craft", "item_name": "shield"},
        "合成盾牌",
    )
    hunt_cow = _build_resonance_topic_key(
        "minecraft",
        "mc_goal_completed",
        {"action_type": "hunt", "target_mob": "cow"},
        "狩猎牛",
    )
    attack_blaze = _build_resonance_topic_key(
        "minecraft",
        "mc_goal_completed",
        {"action_type": "attack", "target_mob": "blaze"},
        "击杀烈焰人",
    )
    smelt_iron = _build_resonance_topic_key(
        "minecraft",
        "mc_goal_completed",
        {"action_type": "smelt", "item_name": "iron_ingot", "mode": "smelt"},
        "烧炼铁锭",
    )
    interact_portal = _build_resonance_topic_key(
        "minecraft",
        "mc_goal_completed",
        {"action_type": "interact", "mode": "light_portal"},
        "点亮传送门",
    )
    farm_wheat = _build_resonance_topic_key(
        "minecraft",
        "mc_goal_completed",
        {"action_type": "farm", "crop": "wheat", "mode": "harvest"},
        "收割小麦",
    )

    assert craft_pick == "mc:mc_goal_completed:iron_pickaxe"
    assert craft_shield == "mc:mc_goal_completed:shield"
    assert hunt_cow == "mc:mc_goal_completed:cow"
    assert attack_blaze == "mc:mc_goal_completed:blaze"
    assert smelt_iron == "mc:mc_goal_completed:iron_ingot"
    assert interact_portal == "mc:mc_goal_completed:light_portal"
    assert farm_wheat == "mc:mc_goal_completed:wheat"
    assert (
        len(
            {
                craft_pick,
                craft_shield,
                hunt_cow,
                attack_blaze,
                smelt_iron,
                interact_portal,
                farm_wheat,
            }
        )
        == 7
    )


async def test_minecraft_slot_canonical_actions_snapshot_and_node_adapter_timeout(settings, store):
    ws = WorldStateManager(settings, store)
    await ws.initialize()
    recorded_calls: list[tuple[str, dict[str, Any], float | None]] = []

    class RecordingTransport:
        def connected(self) -> bool:
            return True

        async def call(
            self,
            action: str,
            params: dict[str, Any],
            *,
            timeout: float | None = None,  # noqa: ASYNC109
        ) -> dict[str, Any]:
            recorded_calls.append((action, dict(params), timeout))
            return {
                "ok": True,
                "accepted": True,
                "bridge_ready": True,
                "mc_enabled": True,
                "mc_configured": True,
                "paused": False,
                "partial": True,
                "steps_completed": ["gather:oak_log"],
                "station_pos": [10, 64, -5],
                "summary": "已阶段完成筹料",
                "snapshot": {
                    "connected": True,
                    "dimension": "minecraft:the_nether",
                    "pos": [10, 64, -5],
                    "health": 18,
                    "food": 16,
                    "active_task": "acquire",
                    "activity": "筹料:iron_pickaxe",
                    "nearby_entities": ["piglin"],
                    "nearby_players": ["Boiser"],
                    "equipment": {"main_hand": "minecraft:iron_pickaxe", "feet": "golden_boots"},
                    "inventory_summary": ["minecraft:cooked_beef:8", "obsidian:10"],
                    "free_slots": 20,
                    "safe_food_count": 8,
                    "in_water": False,
                    "in_shelter": True,
                    "sky_exposed": False,
                    "sky_light": 0,
                    "combat_mode": "guard",
                    "guard_target": "Boiser",
                    "time_of_day": "night",
                    "nearby_resources": ["minecraft:ancient_debris", "obsidian"],
                    "reflex_modes": ["auto_eat", "hazard_lava", "hazard_freeze", "hazard_contact"],
                    "last_death_pos": [1, 32, 9],
                    "last_death_dimension": "minecraft:overworld",
                    "last_death_at": 1700000100.0,
                    "cave_entry_pos": [0, 70, 0],
                    "wearing_gold_armor": True,
                    "has_water_bucket": True,
                    "updated_at": 1700000200.0,
                },
            }

    mc = MinecraftSlotModule(settings, world_state=ws, node_online=lambda: True)
    adapter = MinecraftNodeAdapter(mc, lambda: RecordingTransport(), lambda coro: None)
    mc.remote_dispatcher = adapter.dispatch

    action_names = {a.name for a in mc.actions()}
    expected_actions = {
        "mc.connect",
        "mc.disconnect",
        "mc.build_plan",
        "mc.explore",
        "mc.mine",
        "mc.gather",
        "mc.craft",
        "mc.acquire",
        "mc.smelt",
        "mc.hunt",
        "mc.attack",
        "mc.sleep",
        "mc.chest",
        "mc.drop_junk",
        "mc.place",
        "mc.give",
        "mc.shelter",
        "mc.guard",
        "mc.evade",
        "mc.farm",
        "mc.interact",
        "mc.goto",
        "mc.follow",
        "mc.chat",
        "mc.observe",
        "mc.look_signs",
        "mc.stop",
        "mc.idle",
        "mc.status",
        "mc.pause",
        "mc.resume",
    }
    assert expected_actions <= action_names

    # Availability rules: connect available when bridge ready & offline; disconnect unavailable.
    mc.apply_status({"bridge_ready": True, "connected": False})
    assert mc.action_unavailable("connect") is None
    assert mc.action_unavailable("disconnect") == "mc_server_not_connected"

    # Dispatch rich goal -> passes all fields + 50.0s timeout + ingests canonical snapshot.
    res = await mc.dispatch_goal(
        {
            "action_type": "smelt",
            "item_name": "raw_iron",
            "fuel_name": "coal",
            "mode": "smelt",
            "count": 4,
            "target_y": 16,
            "crop": "wheat",
            "max_stacks": 3,
            "x": 12,
            "y": 64,
            "z": -4,
        }
    )
    assert res.ok is True
    assert res.artifacts["partial"] is True
    assert res.artifacts["station_pos"] == [10, 64, -5]
    assert len(recorded_calls) == 1
    called_action, called_params, called_timeout = recorded_calls[0]
    assert called_action == "mc.dispatch_goal"
    assert called_timeout is not None and called_timeout >= 50.0
    assert called_params["fuel_name"] == "coal"
    assert called_params["max_stacks"] == 3
    assert called_params["target_y"] == 16
    assert called_params["crop"] == "wheat"
    assert (called_params["x"], called_params["y"], called_params["z"]) == (12.0, 64.0, -4.0)

    # Snapshot normalized dimension & preserved all survival + new fields.
    assert mc.snapshot.dimension == "the_nether"
    assert mc.snapshot.last_death_dimension == "overworld"
    assert mc.snapshot.last_death_pos == (1.0, 32.0, 9.0)
    assert mc.snapshot.last_death_at == 1700000100.0
    assert mc.snapshot.cave_entry_pos == (0.0, 70.0, 0.0)
    assert mc.snapshot.wearing_gold_armor is True
    assert mc.snapshot.has_water_bucket is True
    assert mc.snapshot.nearby_players == ("Boiser",)
    assert mc.snapshot.safe_food_count == 8
    assert mc.snapshot.reflex_modes == [
        "auto_eat",
        "hazard_lava",
        "hazard_freeze",
        "hazard_contact",
    ]
    assert mc.action_unavailable("connect") == "mc_already_connected"
    assert mc.action_unavailable("disconnect") is None

    # Disconnecting clears all live survival fields cleanly.
    await mc.update_snapshot({"connected": False, "bridge_ready": True, "activity": "已下线"})
    assert mc.snapshot.active_task == ""
    assert mc.snapshot.nearby_players == ()
    assert mc.snapshot.safe_food_count is None
    assert mc.snapshot.in_shelter is False
    assert mc.snapshot.reflex_modes == []
    assert mc.snapshot.last_death_pos is None
    assert mc.snapshot.cave_entry_pos is None
    assert mc.snapshot.wearing_gold_armor is False
    assert mc.snapshot.has_water_bucket is False


async def test_domain_bridge_mc_dispatch_goal_timeout_cascade(settings, store):
    seen_timeouts: list[float | None] = []

    class FakeNode:
        async def call(
            self,
            action: str,
            params: dict[str, Any],
            *,
            timeout: float | None = None,  # noqa: ASYNC109
        ) -> dict[str, Any]:
            seen_timeouts.append(timeout)
            return {"ok": True, "accepted": True, "action": action, "params": params}

    sent_frames: list[dict[str, Any]] = []
    fake_service = SimpleNamespace(node_transport=FakeNode())
    bus = PluginBus(settings, store, fake_service)

    async def fake_send(_session: Any, payload: dict[str, Any]) -> None:
        sent_frames.append(payload)

    bus._send_frame = fake_send  # type: ignore[method-assign]

    spawned: list[Any] = []

    class FakeCtx:
        def spawn(self, coro: Any, *, name: str = "") -> None:
            spawned.append(coro)

    session = SimpleNamespace(
        plugin_id="minecraft",
        scopes=frozenset({"actions", "sensors", "node_bridge"}),
        inflight_node_calls=0,
        closed=False,
        fiber=SimpleNamespace(state="active"),
        ctx=FakeCtx(),
    )

    await bus._handle_node_call(
        session,  # type: ignore[arg-type]
        {
            "type": "node.call",
            "id": "req-mc-timeout-1",
            "action": "mc.dispatch_goal",
            "params": {"action_type": "acquire", "item_name": "iron_pickaxe"},
        },
    )
    assert len(spawned) == 1
    await spawned[0]
    assert seen_timeouts == [_MC_DISPATCH_GOAL_RPC_TIMEOUT]
    assert _MC_DISPATCH_GOAL_RPC_TIMEOUT >= 50.0
    assert sent_frames[-1]["ok"] is True


async def test_admin_mc_goal_accepts_full_canonical_actions_and_preserves_telemetry(settings):
    settings.admin_token = SecretStr(TOKEN)
    settings.owner_qq_id = "20000"
    nt = FakeNodeTransport(is_connected=True)
    nt.responses["mc.dispatch_goal"] = lambda params: {
        "ok": True,
        "accepted": True,
        "bridge_ready": True,
        "mc_enabled": True,
        "mc_configured": True,
        "paused": False,
        "summary": f"ok:{params.get('action_type')}",
    }
    app = create_app(
        settings,
        gateway_factory=lambda *_: FakeGateway(),
        start_workers=False,
    )
    async with app.router.lifespan_context(app):
        svc = app.state.service
        svc.node_transport = nt
        mc_mod = svc.modules.get("minecraft")
        assert isinstance(mc_mod, MinecraftSlotModule)
        mc_mod.node_online = nt.connected
        await mc_mod.update_snapshot(
            {
                "connected": True,
                "bridge_ready": True,
                "mc_enabled": True,
                "mc_configured": True,
                "dimension": "minecraft:overworld",
                "pos": [1, 64, 2],
                "health": 20,
                "food": 18,
                "active_task": "craft",
                "safe_food_count": 6,
                "in_shelter": True,
                "sky_exposed": True,
                "sky_light": 15,
                "reflex_modes": ["auto_eat"],
                "nearby_players": ["Boiser"],
                "last_death_pos": [3, 60, 4],
                "last_death_dimension": "minecraft:the_nether",
                "last_death_at": 1700000000.0,
                "cave_entry_pos": [0, 64, 0],
                "wearing_gold_armor": True,
                "has_water_bucket": True,
            }
        )

        # Verify _collect_mc_agent_status preserves survival + brain telemetry cleanly.
        orig_status = mc_mod.status_dict
        mc_mod.status_dict = lambda: {  # type: ignore[method-assign]
            **orig_status(),
            "brain_enabled": True,
            "brain_active": True,
            "session_intent": "挖铁做装备",
            "active_plan": "采集铁矿",
            "progression_stage": "iron",
            "chest_contents": {"chest": ["iron_ingot:12"]},
            "waypoints": {"home": [0, 64, 0]},
        }
        collected = _collect_mc_agent_status(svc)
        assert collected["dimension"] == "overworld"
        assert collected["last_death_dimension"] == "the_nether"
        assert collected["safe_food_count"] == 6
        assert collected["wearing_gold_armor"] is True
        assert collected["has_water_bucket"] is True
        assert collected["brain_enabled"] is True
        assert collected["progression_stage"] == "iron"
        assert collected["chest_contents"] == {"chest": ["iron_ingot:12"]}
        assert collected["waypoints"] == {"home": [0, 64, 0]}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers={"Authorization": "Bearer " + TOKEN},
        ) as client:
            canonical_payloads = [
                {"action_type": "gather", "block_type": "oak_log", "count": 4, "view": "module"},
                {"action_type": "follow", "target_player": "Boiser", "view": "module"},
                {"action_type": "observe", "view": "module"},
                {"action_type": "craft", "item_name": "iron_pickaxe", "count": 1, "view": "module"},
                {"action_type": "acquire", "item_name": "shield", "view": "module"},
                {
                    "action_type": "smelt",
                    "item_name": "raw_iron",
                    "fuel_name": "coal",
                    "mode": "smelt",
                    "count": 3,
                    "view": "module",
                },
                {"action_type": "hunt", "target_mob": "cow", "count": 2, "view": "module"},
                {"action_type": "attack", "target_mob": "zombie", "count": 1, "view": "module"},
                {"action_type": "sleep", "view": "module"},
                {"action_type": "chest", "mode": "inspect", "view": "module"},
                {"action_type": "drop_junk", "max_stacks": 4, "view": "module"},
                {
                    "action_type": "place",
                    "item_name": "torch",
                    "x": 1,
                    "y": 64,
                    "z": 2,
                    "view": "module",
                },
                {
                    "action_type": "give",
                    "target_player": "Boiser",
                    "item_name": "bread",
                    "count": 2,
                    "view": "module",
                },
                {"action_type": "shelter", "mode": "enter", "view": "module"},
                {"action_type": "guard", "target_player": "Boiser", "view": "module"},
                {"action_type": "evade", "view": "module"},
                {
                    "action_type": "farm",
                    "mode": "harvest",
                    "crop": "wheat",
                    "radius": 12,
                    "count": 8,
                    "view": "module",
                },
                {
                    "action_type": "interact",
                    "mode": "reclaim_station",
                    "station_type": "crafting_table",
                    "view": "module",
                },
                {
                    "action_type": "goto",
                    "x": 500,
                    "z": -400,
                    "xz_only": True,
                    "max_distance": 1500.0,
                    "view": "module",
                },
                {"action_type": "interact", "mode": "light_portal", "view": "module"},
                {"action_type": "mine", "mode": "branch", "target_y": -58, "view": "module"},
            ]
            for payload in canonical_payloads:
                app.state.admin_auth.actions.clear()
                res = await client.post("/admin/api/life/mc/goal", json=payload)
                assert res.status_code == 200, (payload, res.text)
                body = res.json()
                assert body["status"] == "ok", (payload, body)
                assert body["mc_status"]["progression_stage"] == "iron"

            # Unknown action, dead farm mode, out-of-range bounds, or forbidden field rejected 400.
            app.state.admin_auth.actions.clear()
            for bad in (
                {"action_type": "teleport_op"},
                {"action_type": "interact", "mode": "invalid_mode"},
                {"action_type": "farm", "mode": "breed"},
                {"action_type": "farm", "mode": "harvest", "radius": 1},
                {"action_type": "farm", "mode": "harvest", "radius": 25},
                {"action_type": "farm", "mode": "harvest", "count": 17},
                {"action_type": "attack", "target_mob": "zombie", "max_distance": 3.0},
                {"action_type": "attack", "target_mob": "zombie", "max_distance": 33.0},
                {"action_type": "goto", "x": 10, "z": 20, "max_distance": 3000.0},
                {"action_type": "farm", "host": "127.0.0.1"},
            ):
                bad_res = await client.post("/admin/api/life/mc/goal", json=bad)
                assert bad_res.status_code == 400, (bad, bad_res.text)


async def test_mc_node_adapter_forwards_station_type_xz_only_and_all_passthrough_artifacts(
    settings, store
):
    ws = WorldStateManager(settings, store)
    await ws.initialize()
    calls: list[tuple[str, dict[str, Any]]] = []

    class RecordingTransport:
        def connected(self) -> bool:
            return True

        async def call(
            self,
            action: str,
            params: dict[str, Any],
            *,
            timeout: float | None = None,  # noqa: ASYNC109
        ) -> dict[str, Any]:
            _ = timeout
            calls.append((action, dict(params)))
            return {
                "ok": True,
                "accepted": True,
                "bridge_ready": True,
                "connected": True,
                "chest_summary": ["iron_ingot:12"],
                "killed_count": 2,
                "attacked_count": 3,
                "harvested_count": 5,
                "planted_count": 5,
                "segments_completed": 4,
                "remaining_distance": 12.5,
                "heading": "NE",
                "bearing_deg": 45,
                "used_cave_breadcrumb": True,
                "station_type": "furnace",
                "furnace_pos": [1, 64, 2],
                "placed_pos": [3, 64, 4],
                "shelter_pos": [5, 64, 6],
            }

    mc = MinecraftSlotModule(settings, world_state=ws, node_online=lambda: True)
    adapter = MinecraftNodeAdapter(mc, lambda: RecordingTransport(), lambda coro: None)
    mc.remote_dispatcher = adapter.dispatch

    res_interact = await mc.dispatch_goal(
        {"action_type": "interact", "mode": "reclaim_station", "station_type": "furnace"}
    )
    assert res_interact.ok is True
    assert calls[-1][1]["station_type"] == "furnace"
    for expected_key in (
        "chest_summary",
        "killed_count",
        "attacked_count",
        "harvested_count",
        "planted_count",
        "segments_completed",
        "remaining_distance",
        "heading",
        "bearing_deg",
        "used_cave_breadcrumb",
        "station_type",
        "furnace_pos",
        "placed_pos",
        "shelter_pos",
    ):
        assert expected_key in res_interact.artifacts, expected_key

    # goto forwards xz_only=True and omits default xz_only=False.
    await mc.dispatch_goal(
        {"action_type": "goto", "x": 200, "z": -100, "xz_only": True, "max_distance": 1200.0}
    )
    assert calls[-1][1]["xz_only"] is True
    assert calls[-1][1]["max_distance"] == 1200.0

    await mc.dispatch_goal({"action_type": "goto", "x": 10, "y": 64, "z": 20, "xz_only": False})
    assert "xz_only" not in calls[-1][1]


@pytest.mark.parametrize("raw_dim,expected", [("minecraft:overworld", "overworld"), ("", "")])
def test_admin_dimension_normalization_helper(raw_dim: str, expected: str):
    svc = SimpleNamespace(
        modules=SimpleNamespace(
            get=lambda _name: SimpleNamespace(
                status_dict=lambda: {"dimension": raw_dim, "last_death_dimension": raw_dim}
            )
        )
    )
    st = _collect_mc_agent_status(svc)
    assert st["dimension"] == expected
    assert st["last_death_dimension"] == expected
