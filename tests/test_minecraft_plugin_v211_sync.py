"""End-to-end tests for Minecraft plugin v2.11 World Engine integration upgrades."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from hakimi.modules.actions import ActionCall
from hakimi.plugin_bus import RemoteModuleProxy
from hakimi.plugin_bus.protocol import _sanitize_payload
from plugins.minecraft.play_brain import McBrainConfig
from plugins.minecraft.plugin_main import MinecraftPlugin
from tests.helpers.mc_play_brain import (
    NOW,
    allow_budget,
    connect_mc_plugin_on_bus,
    connected_snapshot,
    make_decision_json,
    make_mc_node_transport,
    make_unit_mc_plugin,
    pass_screen,
    wait_until,
)
from tests.helpers.mc_play_brain import brain_bus_env as brain_bus_env
from tests.test_phase2_hotplug_plugins import _BiPipe


@pytest.mark.asyncio
async def test_peaceful_solo_recap_progression_milestones_and_patrol_summary_e2e(
    brain_bus_env: Any,
) -> None:
    """Verify solo recaps, stage/dim milestones, rare-find patrol_summary, and chat privacy."""
    _, svc, bus, gw = brain_bus_env
    now_box = [NOW]
    action_queue: list[dict[str, Any]] = [
        {"ok": True, "accepted": True, "block": "oak_log", "collected_count": 4},
        {"ok": True, "accepted": True, "summary": "周围是一片橡树林"},
    ]

    def _dispatch(params: dict[str, Any]) -> dict[str, Any]:
        if params.get("action_type") in ("gather", "observe") and action_queue:
            return action_queue.pop(0)
        return {"ok": True, "accepted": True, "bridge_ready": True}

    nt = make_mc_node_transport(dispatch_goal=_dispatch)
    svc.node_transport = nt

    decisions = [
        make_decision_json("gather", block_type="oak_log", count=4, reason="砍树起步"),
        make_decision_json("observe", reason="观察地形"),
    ]

    async def _fake_generate(*_args: Any, **_kwargs: Any) -> str:
        return decisions.pop(0)

    gw.generate = _fake_generate  # type: ignore[method-assign]

    async with connect_mc_plugin_on_bus(
        bus,
        clock=lambda: now_box[0],
        brain_config=McBrainConfig(
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
            pure_virtual_clock=True,
        ),
    ) as (plugin, _pipe):
        # 1. Peaceful solo session: 0 players, 0 deaths, 0 alerts
        await plugin.dispatch_goal({"action_type": "connect", "intent": "独自开荒铁器"})
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(nearby_players=[], updated_at=now_box[0]),
            }
        )
        await wait_until(lambda: plugin.snapshot.connected is True)

        # Meaningful gather succeeds -> recorded in _session_milestones; routine observe ignored.
        await plugin.brain.step_once("cruise")
        assert "采集oak_log" in plugin.brain._session_milestones
        before_observe = list(plugin.brain._session_milestones)
        await plugin.brain.step_once("cruise")
        assert plugin.brain._session_milestones == before_observe

        # Stage upgrade wood -> iron -> first Nether transition emits high mc_progression_milestone.
        now_box[0] += 90.0
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(
                    nearby_players=[],
                    equipment={"main_hand": "iron_pickaxe"},
                    inventory_summary=["iron_pickaxe:1", "cooked_beef:8"],
                    updated_at=now_box[0],
                ),
            }
        )
        await wait_until(lambda: plugin.brain._progression.highest_stage == "iron")

        # First Nether transition emits high mc_progression_milestone with first_dimension_entry.
        now_box[0] += 30.0
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(
                    dimension="the_nether",
                    nearby_players=[],
                    equipment={"main_hand": "diamond_pickaxe", "head": "golden_helmet"},
                    inventory_summary=["diamond_pickaxe:1"],
                    updated_at=now_box[0],
                ),
            }
        )
        await wait_until(lambda: "the_nether" in plugin.brain._progression.visited_dimensions)

        # Rare find milestone attaches safe Chinese patrol_summary.
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.milestone",
                "payload": {
                    "event_type": "mc_rare_find",
                    "importance": "high",
                    "event_id": "rare-debris-1",
                    "payload": {"block": "ancient_debris", "dimension": "the_nether"},
                },
            }
        )

        async def _events_of(etype: str) -> list[Any]:
            async with svc.store.lock:
                rows = await svc.store.all(
                    "SELECT * FROM global_events WHERE source_module='minecraft' AND event_type=? "
                    "ORDER BY created_at ASC, rowid ASC",
                    (etype,),
                )
            return [svc.world_state.event_from_row(r) for r in rows]

        for _ in range(60):
            if (
                len(await _events_of("mc_progression_milestone")) >= 2
                and len(await _events_of("mc_rare_find")) >= 1
            ):
                break
            await asyncio.sleep(0.02)

        prog_events = await _events_of("mc_progression_milestone")
        assert len(prog_events) == 2
        assert all(ev.importance == "high" for ev in prog_events)
        stages = [ev.payload["stage"] for ev in prog_events]
        assert stages == ["iron", "nether"]
        assert "铁器阶段" in prog_events[0].payload["patrol_summary"]
        assert "下界" in prog_events[1].payload["patrol_summary"]
        assert prog_events[1].payload["first_dimension_entry"] is True

        rare_events = await _events_of("mc_rare_find")
        assert len(rare_events) == 1
        assert rare_events[0].payload["block"] == "ancient_debris"
        assert "远古残骸" in rare_events[0].payload["patrol_summary"]
        assert "下界" in rare_events[0].payload["patrol_summary"]

        # PatrolDiary records clean Chinese patrol_summary (never raw JSON).
        diary_mod = svc.modules.systems["patrol_diary"]
        assert await diary_mod.record_milestone(prog_events[0], now_box[0]) is True
        assert await diary_mod.record_milestone(rare_events[0], now_box[0]) is True

        # Disconnect peaceful solo session -> MUST emit mc_session_recap with stage & goals.
        await plugin.dispatch_goal({"action_type": "disconnect"})
        for _ in range(60):
            if len(await _events_of("mc_session_recap")) >= 1:
                break
            await asyncio.sleep(0.02)

        recaps = await _events_of("mc_session_recap")
        assert len(recaps) == 1
        recap_payload = recaps[0].payload
        assert recap_payload["progression_stage"] == "nether"
        assert "采集oak_log" in recap_payload["summary"]
        assert "晋升铁器阶段" in recap_payload["summary"]
        assert "首次踏入下界" in recap_payload["summary"]
        assert "下界探索" in recap_payload["patrol_summary"]
        assert "采集oak_log" in recap_payload["patrol_summary"]
        # Completed recaps & milestones NEVER create pending event_ledger rows.
        assert await svc.event_ledger.read(include_owner_private=True) == []

        # 2. Co-op session with private player chat -> patrol_summary & context MUST NOT leak chat!
        now_box[0] += 120.0
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(
                    nearby_players=["M1haiier"],
                    equipment={"main_hand": "iron_pickaxe"},
                    updated_at=now_box[0],
                ),
            }
        )
        await wait_until(lambda: plugin.snapshot.connected is True)
        plugin.brain._record_turn_recap(
            chat_batch=[("M1haiier", "这是私密聊天暗号SECRET_CHAT_99")],
            clean_say="好哒记住啦",
            action="mine",
            action_ok=True,
            outcome_note="mine:iron_orex3",
            last_res={"ok": True, "block": "iron_ore"},
        )
        await plugin.dispatch_goal({"action_type": "disconnect"})
        for _ in range(60):
            if len(await _events_of("mc_session_recap")) >= 2:
                break
            await asyncio.sleep(0.02)
        coop_recap = (await _events_of("mc_session_recap"))[-1].payload
        assert "SECRET_CHAT_99" in coop_recap["summary"]
        assert "SECRET_CHAT_99" not in coop_recap["patrol_summary"]
        assert "挖矿iron_ore" in coop_recap["patrol_summary"]
        assert "SECRET_CHAT_99" not in plugin.format_sensor_summary()
        assert "SECRET_CHAT_99" not in json.dumps(plugin.build_context_data(), ensure_ascii=False)
        # Re-connecting with iron gear (<= highest_stage 'nether') does NOT re-emit milestone.
        assert len(await _events_of("mc_progression_milestone")) == 2


@pytest.mark.asyncio
async def test_offline_progression_kv_rich_sensors_context_read_and_fingerprint_e2e(
    brain_bus_env: Any,
) -> None:
    """Verify KV progression persistence, rich sensors, context.read, and planning fingerprint."""
    _, svc, bus, _ = brain_bus_env
    now_box = [NOW]
    nt = make_mc_node_transport()
    svc.node_transport = nt

    token, _ = await bus.create_plugin(
        "minecraft",
        "Minecraft",
        ["actions", "sensors", "node_bridge", "thinking_scenes"],
        node_region="CN",
    )
    pipe1 = _BiPipe(bus, "minecraft")
    plugin1 = MinecraftPlugin(
        ws_url="ws://127.0.0.1:12141/ws/plugin",
        token=token,
        clock=lambda: now_box[0],
        connect_factory=pipe1.connect_factory,
        enable_brain=True,
        brain_config=McBrainConfig(
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
            pure_virtual_clock=True,
        ),
    )
    await plugin1.client.start()
    try:
        assert await plugin1.client.wait_connected(timeout=2.0)
        await wait_until(lambda: isinstance(svc.modules.get("minecraft"), RemoteModuleProxy))
        await wait_until(lambda: plugin1.bridge_ready is True)
        proxy1 = svc.modules.get("minecraft")
        assert isinstance(proxy1, RemoteModuleProxy)
        assert "context_data" in proxy1.capabilities

        fp_idle = proxy1.planning_fingerprint()
        assert "connected=0" in fp_idle

        # Go online -> advance to iron, set intent/plan/waypoints/players, verify online sensor & fp
        await plugin1.dispatch_goal({"action_type": "connect", "intent": "建铁器营地"})
        plugin1.brain._active_plan = "挖铁矿做盾牌"
        plugin1.brain.record_waypoint("home", (10, 64, -20), dimension="overworld")
        plugin1.brain.record_waypoint("chest", (12, 64, -18), dimension="overworld")
        await plugin1.brain._save_waypoints_safe()
        await bus.relay_node_event(
            {
                "type": "event",
                "event": "mc.snapshot",
                "payload": connected_snapshot(
                    nearby_players=["M1haiier"],
                    equipment={"main_hand": "iron_pickaxe"},
                    inventory_summary=["iron_pickaxe:1", "iron_ingot:6"],
                    updated_at=now_box[0],
                ),
            }
        )
        await wait_until(
            lambda: (
                proxy1.status_dict().get("connected") is True
                and proxy1.status_dict().get("brain", {}).get("progression_stage") == "iron"
            )
        )
        online_sensor = await proxy1.get_sensor_summary()
        assert "阶段:iron" in online_sensor
        assert "玩家:M1haiier" in online_sensor
        assert "意图:建铁器营地" in online_sensor
        assert "计划:挖铁矿做盾牌" in online_sensor

        fp_online = proxy1.planning_fingerprint()
        assert "stage=iron" in fp_online
        assert "players=1" in fp_online
        assert fp_online != fp_idle

        # Register build idea -> fingerprint changes again!
        bp_res = await plugin1.dispatch_goal({"action_type": "build_plan", "topic": "樱花树屋"})
        assert bp_res["ok"] is True
        await wait_until(
            lambda: (
                "樱花树屋"
                in (proxy1.status_dict().get("brain", {}).get("pending_build_ideas") or [])
            )
        )
        fp_with_idea = proxy1.planning_fingerprint()
        assert fp_with_idea != fp_online
        assert "ideas=1:" in fp_with_idea

        # Complete an action & disconnect cleanly so last_session_summary persists to KV.
        now_box[0] += 120.0
        plugin1.brain._record_turn_recap(
            action="acquire",
            action_ok=True,
            outcome_note="acquired:iron_pickaxe",
            last_res={"ok": True, "item_name": "iron_pickaxe"},
        )
        await plugin1.dispatch_goal({"action_type": "disconnect"})
        await plugin1.brain.save_progression_state()
        await plugin1.brain._save_waypoints_safe()

        # Verify status_dict fits comfortably inside _sanitize_payload's 48-key cap!
        raw_st = plugin1.status_dict()
        assert len(raw_st) <= 38
        sanitized_st = _sanitize_payload(raw_st, svc.s)
        for req in (
            "nearby_players",
            "nearby_entities",
            "recent_chat_or_sign",
            "nearby_resources",
            "planning_fingerprint",
            "brain",
        ):
            assert req in sanitized_st, f"missing sanitized top-level status key: {req}"
        brain_st = sanitized_st["brain"]
        for req in (
            "progression_stage",
            "pending_build_ideas",
            "last_session_summary",
            "action_log",
            "brain_busy",
            "brain_screen_blocked_count",
            "brain_cruise_skipped_count",
            "brain_layer1_routed_count",
        ):
            assert req in brain_st, f"missing sanitized brain status key: {req}"
    finally:
        await plugin1.close()
        await pipe1.shutdown()

    await wait_until(lambda: svc.modules.get("minecraft") is None)

    # Restart brand-new MinecraftPlugin instance (offline!) -> loads persisted KV state!
    pipe2 = _BiPipe(bus, "minecraft")
    plugin2 = MinecraftPlugin(
        ws_url="ws://127.0.0.1:12141/ws/plugin",
        token=token,
        clock=lambda: now_box[0],
        connect_factory=pipe2.connect_factory,
        enable_brain=True,
        brain_config=McBrainConfig(
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
            pure_virtual_clock=True,
        ),
    )
    await plugin2.client.start()
    try:
        assert await plugin2.client.wait_connected(timeout=2.0)
        await wait_until(lambda: isinstance(svc.modules.get("minecraft"), RemoteModuleProxy))
        await wait_until(lambda: plugin2.bridge_ready is True)
        proxy2 = svc.modules.get("minecraft")
        assert isinstance(proxy2, RemoteModuleProxy)

        # Offline telemetry NEVER regresses to "wood"!
        assert plugin2.snapshot.connected is False
        assert plugin2.brain.telemetry()["progression_stage"] == "iron"
        assert proxy2.status_dict()["brain"]["progression_stage"] == "iron"
        assert "stage=iron" in proxy2.planning_fingerprint()
        assert "players=0" in proxy2.planning_fingerprint()
        assert "ideas=1:" in proxy2.planning_fingerprint()

        # Offline sensor summary shows rich stage, camp, last session brief, and pending build idea!
        offline_sensor = await proxy2.get_sensor_summary()
        assert offline_sensor != "MC躯干就绪(待机)"
        assert "MC待机" in offline_sensor
        assert "阶段:iron" in offline_sensor
        assert "营地:home,chest" in offline_sensor
        assert "上次:" in offline_sensor
        assert "待建:樱花树屋" in offline_sensor

        # context.read RPC works offline through ModuleRegistry.context_data -> module_context!
        raw_ctx = await proxy2.context_data(limit=4, now=now_box[0])
        assert raw_ctx["connected"] is False
        assert raw_ctx["progression_stage"] == "iron"
        assert "iron_pickaxe" in raw_ctx["gear_summary"]
        assert "获取iron_pickaxe" in raw_ctx["last_session_summary"]
        assert raw_ctx["pending_build_ideas"] == ["樱花树屋"]
        assert raw_ctx["camp_waypoints"] == {"home": [10, 64, -20], "chest": [12, 64, -18]}
        assert raw_ctx["nearby_players"] == []

        merged_ctx = await svc.modules.context_data(limit=4, now=now_box[0])
        assert "minecraft" in merged_ctx.get("module_context", {})
        assert "樱花树屋" in merged_ctx["module_context"]["minecraft"]
        assert "iron" in merged_ctx["module_context"]["minecraft"]
    finally:
        await plugin2.close()
        await pipe2.shutdown()


@pytest.mark.asyncio
async def test_build_plan_offline_kv_event_ledger_brain_awareness_and_availability_e2e(
    brain_bus_env: Any,
) -> None:
    """Verify mc.build_plan works offline into KV + EventLedger, caps at 5, and surfaces to L2."""
    _, svc, bus, _ = brain_bus_env
    now_box = [NOW]
    # CN node completely offline initially!
    nt = make_mc_node_transport()
    nt._connected = False
    svc.node_transport = nt

    async with connect_mc_plugin_on_bus(
        bus,
        clock=lambda: now_box[0],
        wait_bridge_ready=False,
        brain_config=McBrainConfig(
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
            pure_virtual_clock=True,
        ),
    ) as (plugin, _pipe):
        await wait_until(lambda: isinstance(svc.modules.get("minecraft"), RemoteModuleProxy))
        assert plugin.node_online is False
        assert plugin.bridge_ready is False

        # Availability: mc.connect blocked by node_disconnected, mc.build_plan STILL available!
        unavail = plugin.compute_unavailable_actions()
        assert unavail["mc.connect"] == "node_disconnected"
        assert unavail["mc.disconnect"] == "mc_server_not_connected"
        assert unavail["mc.build_plan"] is None

        # Dispatch mc.build_plan via ActionCatalog while CN node is offline!
        bp_spec = svc.modules.catalog.actions["mc.build_plan"]
        for topic in ("树屋", "刷铁机", "附魔塔", "自动农场", "树屋", "港口灯塔", "矿车站"):
            args = bp_spec.arguments.model_validate({"topic": topic})
            outcome = await bp_spec.run(
                ActionCall({"origin": "planner", "target_scope": ""}, args, now_box[0])
            )
            assert outcome.status == "done"
            assert outcome.reason == "plan_registered"
            assert outcome.details["result"]["artifacts"]["persisted_kv"] is True
            assert outcome.details["result"]["artifacts"]["bridge_forwarded"] is False

        # Bounded deduplicated ring capped at 5 (oldest '刷铁机' evicted, '树屋' moved newer).
        assert plugin.brain._progression.pending_build_ideas == [
            "附魔塔",
            "自动农场",
            "树屋",
            "港口灯塔",
            "矿车站",
        ]

        # EventLedger received public mc_build_plan entries & evicted '刷铁机' was consumed!
        ledger_items = await svc.event_ledger.read(
            source_module="minecraft", event_type="mc_build_plan", now=now_box[0]
        )
        assert len(ledger_items) == 5
        assert all(it.visibility == "public" for it in ledger_items)
        assert any("矿车站" in it.summary for it in ledger_items)
        assert not any("刷铁机" in it.summary for it in ledger_items)

        # L2 McPlayBrain state payload surfaces pending_build_ideas!
        snap = plugin.apply_snapshot(connected_snapshot(nearby_players=[]))
        gen_payload = plugin.brain._build_generate_payload(
            trigger="cruise", snap=snap, chat_batch=[], event_batch=[]
        )
        assert gen_payload["state"]["pending_build_ideas"] == [
            "附魔塔",
            "自动农场",
            "树屋",
            "港口灯塔",
            "矿车站",
        ]

        # When CN bridge comes online, mc.build_plan ALSO forwards to L0!
        nt._connected = True
        nt.calls.clear()
        plugin.node_online = True
        plugin.bridge_ready = True
        res_online = await plugin.dispatch_goal({"action_type": "build_plan", "topic": "观星台"})
        assert res_online["ok"] is True
        assert res_online["artifacts"]["persisted_kv"] is True
        assert res_online["artifacts"]["bridge_forwarded"] is True
        assert ("mc.dispatch_goal", {"action_type": "build_plan", "topic": "观星台"}) in nt.calls

        # Gating mc.build_plan when MC module disabled or unconfigured:
        plugin._update_bridge_flags({"mc_enabled": False, "mc_configured": True})
        assert plugin.compute_unavailable_actions()["mc.build_plan"] == "mc_disabled"
        plugin._update_bridge_flags({"mc_enabled": True, "mc_configured": False})
        assert plugin.compute_unavailable_actions()["mc.build_plan"] == "mc_unconfigured"
        plugin.enabled = False
        assert plugin.compute_unavailable_actions()["mc.build_plan"] == "module_disabled"


@pytest.mark.asyncio
async def test_bedtime_sleep_server_idle_disconnect_reason_and_wake_failure_cleanup() -> None:
    """Verify bedtime sleep_server=True, idle-disconnect recap+stop, and wake-timeout cleanup."""
    now_box = [NOW]
    bridge_calls: list[tuple[str, dict[str, Any]]] = []
    emitted: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def _fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        bridge_calls.append((action, dict(params)))
        if action == "mc.dispatch_goal" and params.get("action_type") == "connect":
            return {
                "ok": True,
                "accepted": True,
                "bridge_ready": True,
                "snapshot": {"connected": False, "activity": "唤醒MC服务端中"},
            }
        return {"ok": True, "accepted": True, "bridge_ready": True}

    async def _fake_emit(
        event_type: str, payload: dict[str, Any] | None = None, **kwargs: Any
    ) -> None:
        emitted.append((event_type, dict(payload or {}), dict(kwargs)))

    async def _fake_push(_status: dict[str, Any], **_kw: Any) -> None:
        return None

    async def _fake_report_activity(_task: str, **_kw: Any) -> None:
        return None

    plugin = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        bridge=_fake_bridge,
        budget=allow_budget,
        screen=pass_screen,
        emit_world_event=_fake_emit,
        push_status=_fake_push,
        kv_store={},
        brain_config=McBrainConfig(pure_virtual_clock=True),
    )
    plugin.client.report_activity = _fake_report_activity  # type: ignore[method-assign]
    plugin.node_online = True
    try:
        # 1. Bedtime exit_reason="sleeping" with solo bot (no nearby players) -> sleep_server=True!
        await plugin.update_snapshot(connected_snapshot(nearby_players=[]))
        bridge_calls.clear()
        out_bedtime = await plugin._handle_action(
            "disconnect", {"arguments": {"sleep_server": None}, "exit_reason": "sleeping"}
        )
        assert out_bedtime["status"] == "done"
        assert bridge_calls[-1] == (
            "mc.dispatch_goal",
            {"action_type": "disconnect", "sleep_server": True},
        )

        # 2. Explicit sleep_server=False during bedtime is respected!
        await plugin.update_snapshot(connected_snapshot(nearby_players=[]))
        bridge_calls.clear()
        out_explicit_false = await plugin._handle_action(
            "disconnect", {"arguments": {"sleep_server": False}, "exit_reason": "sleeping"}
        )
        assert out_explicit_false["status"] == "done"
        assert bridge_calls[-1] == (
            "mc.dispatch_goal",
            {"action_type": "disconnect", "sleep_server": False},
        )

        # 3. Bedtime with nearby players online -> sends goodbye chat AND sleep_server=False!
        await plugin.update_snapshot(connected_snapshot(nearby_players=["M1haiier"]))
        bridge_calls.clear()
        out_with_player = await plugin._handle_action(
            "disconnect", {"arguments": {}, "exit_reason": "sleeping"}
        )
        assert out_with_player["status"] == "done"
        assert any(
            a == "mc.dispatch_goal" and p.get("action_type") == "chat" and "晚安" in p["message"]
            for a, p in bridge_calls
        )
        assert bridge_calls[-1] == (
            "mc.dispatch_goal",
            {"action_type": "disconnect", "sleep_server": False},
        )

        # 4. mc_idle_disconnected preserves exact reason & calls disconnect(sleep_server=True),
        #    and follow-up offline snapshot does NOT overwrite reason or emit duplicate recap!
        for idle_reason in ("solo_session_limit", "idle_alone"):
            emitted.clear()
            bridge_calls.clear()
            now_box[0] += 100.0
            await plugin.update_snapshot(
                connected_snapshot(nearby_players=[], updated_at=now_box[0])
            )
            plugin.brain._record_turn_recap(
                action="gather",
                action_ok=True,
                outcome_note="gather:oak_logx3",
                last_res={"ok": True, "block": "oak_log"},
            )
            now_box[0] += 90.0
            await plugin._on_node_event(
                {
                    "event": "mc.milestone",
                    "payload": {
                        "event_type": "mc_idle_disconnected",
                        "importance": "normal",
                        "payload": {"reason": idle_reason},
                    },
                }
            )
            # Immediate follow-up offline snapshot from L0 reflex_loop.mjs
            await plugin._on_node_event(
                {
                    "event": "mc.snapshot",
                    "payload": {"connected": False, "bridge_ready": True, "activity": "待机"},
                }
            )
            recaps = [ev for ev in emitted if ev[0] == "mc_session_recap"]
            assert len(recaps) == 1
            assert recaps[0][1]["reason"] == idle_reason
            assert (
                "mc.dispatch_goal",
                {"action_type": "disconnect", "sleep_server": True},
            ) in bridge_calls

        # 5. Wake failure/timeout back to activity=="待机" clears stale session_intent even though
        #    connected NEVER became True!
        conn_res = await plugin.dispatch_goal({"action_type": "connect", "intent": "去下界探险"})
        assert conn_res["ok"] is True
        assert plugin.snapshot.connected is False
        assert plugin.snapshot.activity == "唤醒MC服务端中"
        assert plugin.session_intent == "去下界探险"

        # Wake times out -> CN L0 emits offline snapshot with activity=="待机"
        await plugin._on_node_event(
            {
                "event": "mc.snapshot",
                "payload": {"connected": False, "bridge_ready": True, "activity": "待机"},
            }
        )
        assert plugin.snapshot.connected is False
        assert plugin.session_intent == ""
        assert plugin.brain._session_started_at is None
    finally:
        await plugin.close()


@pytest.mark.asyncio
async def test_status_dict_worst_case_key_budget_and_remote_proxy_survival(
    brain_bus_env: Any,
) -> None:
    """Verify worst-case status_dict() stays <=48 keys and survives RemoteModuleProxy sanitize."""
    _, svc, bus, _ = brain_bus_env
    now_box = [NOW]
    svc.node_transport = make_mc_node_transport()

    async with connect_mc_plugin_on_bus(
        bus,
        clock=lambda: now_box[0],
        brain_config=McBrainConfig(
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
            pure_virtual_clock=True,
        ),
    ) as (plugin, _pipe):
        await wait_until(lambda: isinstance(svc.modules.get("minecraft"), RemoteModuleProxy))
        proxy = svc.modules.get("minecraft")
        assert isinstance(proxy, RemoteModuleProxy)

        plugin.session_intent = "下界探险护卫"
        plugin.brain._active_plan = "采集烈焰棒"
        plugin.brain.record_build_idea("樱花树屋")
        plugin.brain._progression.last_session_summary = (
            "MC独自游玩10分钟（钻石阶段）：挖矿diamond_ore"
        )
        plugin.brain.record_waypoint("home", (10, 64, -20), dimension="overworld")
        plugin.brain.record_chest_waypoint((12, 64, -18), items=["iron_ingot:16"])
        plugin.apply_snapshot(
            connected_snapshot(
                dimension="overworld",
                pos=(15.0, 32.0, -40.0),
                health=14.0,
                food=18.0,
                active_task="guard",
                activity="护卫同伴",
                nearby_players=["M1haiier"],
                equipment={"main_hand": "diamond_pickaxe", "off_hand": "shield"},
                inventory_summary=["diamond_pickaxe:1", "cooked_beef:12"],
                free_slots=18,
                safe_food_count=12,
                in_water=True,
                in_shelter=True,
                sky_exposed=False,
                sky_light=4,
                combat_mode="guard",
                guard_target="M1haiier",
                time_of_day="night",
                reflex_modes=["shield_ready", "auto_eat"],
                wearing_gold_armor=True,
                has_water_bucket=True,
                cave_entry_pos=(10.0, 64.0, -20.0),
                last_death_pos=(42.0, 12.0, -99.0),
                last_death_dimension="the_nether",
                last_death_at=now_box[0] - 30.0,
                updated_at=now_box[0],
            )
        )
        for idx in range(30):
            plugin.brain._append_recent_turn(
                trigger="cruise",
                input_summary="cruise",
                say="",
                action="mine",
                reason=f"step_{idx}",
                outcome="mine:stonex4",
            )

        worst_st = plugin.status_dict()
        assert len(worst_st) <= 40, f"worst-case status_dict exceeded 40 keys: {len(worst_st)}"
        sanitized_default = _sanitize_payload(worst_st, svc.s)
        proxy.apply_remote_status(worst_st)
        remote_st = proxy.status_dict()
        for key in (
            "last_death_pos",
            "last_death_dimension",
            "last_death_at",
            "cave_entry_pos",
            "guard_target",
            "wearing_gold_armor",
            "has_water_bucket",
            "sky_light",
            "nearby_entities",
            "recent_chat_or_sign",
            "nearby_resources",
            "planning_fingerprint",
            "brain",
        ):
            assert key in sanitized_default, f"default _sanitize_payload dropped {key}"
            assert key in remote_st, f"RemoteModuleProxy.apply_remote_status dropped {key}"
        for bkey in (
            "chest_contents",
            "pending_build_ideas",
            "last_session_summary",
            "gear_summary",
            "action_log",
            "brain_busy",
            "brain_layer1_routed_count",
        ):
            assert bkey in sanitized_default["brain"], (
                f"default _sanitize_payload dropped brain.{bkey}"
            )
            assert bkey in remote_st["brain"], f"RemoteModuleProxy dropped brain.{bkey}"
        assert remote_st["last_death_pos"] == [42.0, 12.0, -99.0]
        assert remote_st["last_death_dimension"] == "the_nether"
        assert remote_st["last_death_at"] == pytest.approx(now_box[0] - 30.0)
        assert len(remote_st["brain"]["action_log"]) == 30
        fp = proxy.planning_fingerprint()
        assert fp == worst_st["planning_fingerprint"]
        assert "players=1" in fp
        assert "ideas=1:" in fp
        assert "stage=nether_prep" in fp

        # Verify consume_build_idea & clear_build_ideas consume event_ledger rows end-to-end!
        await plugin.dispatch_goal({"action_type": "build_plan", "topic": "风车谷仓"})
        await plugin.dispatch_goal({"action_type": "build_plan", "topic": "海边灯塔"})

        async def _active_build_plan_summaries() -> list[str]:
            items = await svc.event_ledger.read(
                source_module="minecraft", event_type="mc_build_plan", now=now_box[0]
            )
            return [it.summary for it in items]

        # Wait briefly for WS world.event frames to commit into EventLedger
        for _ in range(30):
            cur = await _active_build_plan_summaries()
            if any("风车谷仓" in s for s in cur) and any("海边灯塔" in s for s in cur):
                break
            await asyncio.sleep(0.01)
        before = await _active_build_plan_summaries()
        assert any("风车谷仓" in s for s in before)
        assert any("海边灯塔" in s for s in before)

        assert await plugin.brain.consume_build_idea("风车谷仓") is True
        mid = await _active_build_plan_summaries()
        assert not any("风车谷仓" in s for s in mid)
        assert any("海边灯塔" in s for s in mid)

        cleared = await plugin.brain.clear_build_ideas()
        assert cleared >= 1
        after = await _active_build_plan_summaries()
        assert after == []
