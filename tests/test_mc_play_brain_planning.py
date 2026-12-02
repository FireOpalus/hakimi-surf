"""Tests for Layer 1 cruise gate, chat-intent routing, real SDK billing, and retreat escalation."""

from __future__ import annotations

import json
from typing import Any

import httpx
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.decision_templates import (
    MC_CHAT_INTENT_TEMPLATE,
    MC_CRUISE_GATE_TEMPLATE,
    MC_CRUISE_STANCES,
)
from hakimi.gemini import GeminiGateway
from hakimi.plugin_bus import PluginBus
from hakimi.plugin_kernel import PluginKernel
from hakimi_plugin_sdk import PluginRpcError
from plugins.minecraft.play_brain import McBrainConfig
from tests.helpers.mc_play_brain import (
    allow_budget,
    connect_mc_plugin_on_bus,
    connected_snapshot,
    make_chat_intent_response,
    make_cruise_gate_response,
    make_decision_json,
    make_mc_node_transport,
    make_unit_mc_plugin,
)
from tests.test_admin import TOKEN
from tests.test_sdk_contract import interaction_response
from tests.test_sdk_contract import sdk_pair as sdk_pair


async def test_mc_play_brain_decisions_cruise_gate_chat_intent_and_survival_milestones() -> None:
    now_box = [1000.0]
    dispatched: list[dict[str, Any]] = []
    screen_calls: list[dict[str, Any]] = []
    generate_calls: list[dict[str, Any]] = []
    screen_response: list[Any] = []
    generate_reply: list[str] = []

    async def _fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        return {"ok": True, "accepted": True}

    async def _fake_screen(payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        screen_calls.append({"payload": payload, "kwargs": kwargs})
        nxt = screen_response.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def _fake_generate(scenario: str, payload: dict[str, Any], **kwargs: Any) -> str:
        generate_calls.append({"scenario": scenario, "payload": payload, "kwargs": kwargs})
        return generate_reply.pop(0)

    plugin = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        brain_config=McBrainConfig(
            chat_debounce_seconds=0.01,
            chat_cooldown_seconds=0.01,
            event_cooldown_seconds=0.01,
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
        ),
        bridge=_fake_bridge,
        budget=allow_budget,
        screen=_fake_screen,
        generate=_fake_generate,
    )
    plugin.apply_snapshot(
        connected_snapshot(
            health=20.0,
            food=20.0,
            combat_mode="evade",
            nearby_players=["M1haiier"],
            nearby_entities=["sheep"],
        )
    )

    try:
        # 1. Cruise gate keep_current -> skips Layer 2 completely (0 generate calls).
        screen_response.append(
            make_cruise_gate_response(
                should_replan=False,
                stance="keep_current",
                replan_noul=0.08,
                replan_confidence=0.92,
                stance_confidence=0.9,
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert len(screen_calls) == 1
        assert screen_calls[-1]["kwargs"]["decision_template"] == MC_CRUISE_GATE_TEMPLATE
        assert len(generate_calls) == 0
        assert dispatched == []
        assert plugin.brain.cruise_skipped_count == 1
        assert plugin.status_dict()["brain"]["brain_cruise_skipped_count"] == 1

        # 2. Cruise high-confidence guard_player -> direct Layer 1 mode switch (0 Layer 2 calls).
        screen_response.append(
            make_cruise_gate_response(
                should_replan=True,
                stance="guard_player",
                replan_noul=0.86,
                replan_confidence=0.86,
                stance_confidence=0.85,
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert len(generate_calls) == 0
        assert dispatched == [{"action_type": "guard", "target_player": "M1haiier"}]
        assert plugin.brain.layer1_routed_count == 1

        # 3. Layer 0 safety red line: creeper nearby blocks Layer 1 from blindly switching to guard!
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(
                health=16.0,
                combat_mode="guard",
                guard_target="M1haiier",
                nearby_entities=["creeper"],
                nearby_players=["M1haiier"],
            )
        )
        screen_response.append(
            make_cruise_gate_response(
                should_replan=True,
                stance="fight_hostiles",
                replan_noul=0.88,
                replan_confidence=0.88,
                stance_confidence=0.9,
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert len(generate_calls) == 0
        assert dispatched == [{"action_type": "evade"}]

        # 4. Cruise low confidence degradation -> conservative mode (no guard, no Layer 2 spend).
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(
                health=9.0,
                combat_mode="guard",
                guard_target="M1haiier",
                nearby_entities=["zombie"],
            )
        )
        screen_response.append(
            make_cruise_gate_response(
                should_replan=True,
                stance="guard_player",
                replan_noul=0.55,
                replan_confidence=0.55,
                replan_confident=False,
                stance_confidence=0.45,
                stance_confident=False,
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert len(generate_calls) == 0
        # HP <= 10 + low confidence conservatively downgrades guard -> evade.
        assert dispatched == [{"action_type": "evade"}]

        # 5. Cruise parameterized stance (craft_gear) wakes Layer 2 with routing_hint.
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(
                health=20.0,
                food=20.0,
                combat_mode="evade",
                inventory_summary=["iron_ingot:5", "stick:4"],
            )
        )
        screen_response.append(
            make_cruise_gate_response(
                should_replan=True,
                stance="craft_gear",
                replan_noul=0.85,
                replan_confidence=0.85,
                stance_confidence=0.84,
            )
        )
        generate_reply.append(
            make_decision_json(
                "craft",
                item_name="iron_sword",
                count=1,
                reason="合成铁剑提升战力",
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert len(generate_calls) == 1
        assert generate_calls[-1]["payload"]["routing_hint"]["stance"] == "craft_gear"
        assert dispatched == [{"action_type": "craft", "item_name": "iron_sword", "count": 1}]

        # 6. Chat intent piggyback: crisp high-confidence "保护我" handled at Layer 1 (0 Layer 2).
        dispatched.clear()
        screen_response.append(
            make_chat_intent_response("guard_player", confidence=0.91, confident=True)
        )
        plugin.brain.on_milestone("mc_player_chat", {"player": "M1haiier", "message": "保护我"})
        await plugin.brain._execute_cycle("player_chat")
        assert screen_calls[-1]["kwargs"]["decision_template"] == MC_CHAT_INTENT_TEMPLATE
        assert len(generate_calls) == 1  # unchanged!
        assert {"action_type": "guard", "target_player": "M1haiier"} in dispatched
        assert any(d.get("action_type") == "chat" for d in dispatched)

        # 7. Chat intent low confidence -> degrades safely to Layer 2 without Layer 1 shortcut.
        dispatched.clear()
        screen_response.append(
            make_chat_intent_response("guard_player", confidence=0.42, confident=False)
        )
        generate_reply.append(
            make_decision_json("none", say="怎么啦喵？", reason="低置信度交由主模型确认")
        )
        plugin.brain.on_milestone(
            "mc_player_chat", {"player": "M1haiier", "message": "那边有点吓人"}
        )
        await plugin.brain._execute_cycle("player_chat")
        assert len(generate_calls) == 2
        assert "routing_hint" not in generate_calls[-1]["payload"]

        # 8. Fast 0-Token survival milestones: mc_creeper_alert & mc_low_food (no wheat vs wheat).
        dispatched.clear()
        gen_before = len(generate_calls)
        screen_before = len(screen_calls)
        plugin.brain.on_milestone(
            "mc_creeper_alert",
            {
                "distance": 5.2,
                "dimension": "overworld",
                "combat_mode": "guard",
                "action": "retreat_standoff",
            },
        )
        await plugin.brain._execute_cycle("milestone_event")
        assert len(generate_calls) == gen_before
        assert len(screen_calls) == screen_before
        assert any("苦力怕" in str(d.get("message") or "") for d in dispatched)
        assert "遇到苦力怕预警" in plugin.brain._session_milestones

        # Low food without wheat -> 0-Token heads-up.
        dispatched.clear()
        plugin.brain.on_milestone(
            "mc_low_food",
            {"food": 10.0, "health": 18.0, "safe_food_count": 0, "dimension": "overworld"},
        )
        await plugin.brain._execute_cycle("milestone_event")
        assert len(generate_calls) == gen_before
        assert any("没吃的" in str(d.get("message") or "") for d in dispatched)

        # Low food WITH wheat:6 -> escalates to Layer 2 so brain can craft bread.
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(inventory_summary=["wheat:6"], nearby_players=["M1haiier"])
        )
        generate_reply.append(
            make_decision_json(
                "craft",
                say="我用小麦合点面包吃喵~",
                item_name="bread",
                count=2,
                reason="食物见底先合面包",
            )
        )
        plugin.brain.on_milestone(
            "mc_low_food",
            {"food": 10.0, "health": 18.0, "safe_food_count": 0, "dimension": "overworld"},
        )
        await plugin.brain._execute_cycle("milestone_event")
        assert len(generate_calls) == gen_before + 1
        assert {"action_type": "craft", "item_name": "bread", "count": 2} in dispatched
    finally:
        await plugin.close()


async def test_mc_cruise_gate_real_sdk_e2e_skips_main_model_and_bills_proactive(
    settings: Any, sdk_pair: Any
) -> None:
    s = settings.model_copy(update={"admin_token": SecretStr(TOKEN), "owner_qq_id": "20000"})
    http_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        http_paths.append(request.url.path)
        if request.url.path.endswith("interactions"):
            return httpx.Response(200, json=interaction_response())
        body = json.loads(request.content)
        assert set(body["questions"]) >= {"is_prompt_injection", "should_replan", "stance"}
        return httpx.Response(
            200,
            json={
                "answers": {
                    "is_prompt_injection": {"type": "noul", "noul": 0.01, "confidence": 0.99},
                    "is_unsafe_or_spam": {"type": "noul", "noul": 0.01, "confidence": 0.99},
                    "should_reply": {"type": "noul", "noul": 0.9, "confidence": 0.9},
                    "should_replan": {"type": "noul", "noul": 0.1, "confidence": 0.9},
                    "stance": {
                        "type": "choice",
                        "choice": "keep_current",
                        "confidence": 0.89,
                        "probabilities": {
                            opt: (0.89 if opt == "keep_current" else 0.022)
                            for opt in MC_CRUISE_STANCES
                        },
                    },
                },
                "usage": {"total_input_tokens": 110, "total_output_tokens": 0, "total_tokens": 110},
            },
        )

    app = create_app(
        s,
        gateway_factory=lambda st, store: GeminiGateway(st, store, *sdk_pair(handler)),
        start_workers=False,
    )
    async with app.router.lifespan_context(app):
        svc = app.state.service
        if getattr(svc, "kernel", None) is None:
            svc.kernel = PluginKernel()
        svc.modules.unregister("minecraft")
        svc.node_transport = make_mc_node_transport(
            status={"connected": False, "bridge_ready": True},
            dispatch_goal={"ok": True, "accepted": True},
        )
        bus: PluginBus = (
            getattr(svc, "plugin_bus", None) or svc.modules.systems["plugin_bus"].plugin_bus
        )

        async with connect_mc_plugin_on_bus(
            bus,
            brain_config=McBrainConfig(
                cruise_interval_seconds=300.0, solo_cruise_interval_seconds=300.0
            ),
        ) as (plugin, _pipe):
            await plugin.update_snapshot(connected_snapshot())

            await plugin.brain._execute_cycle("cruise")
            assert http_paths == ["/v1beta/decisions"]
            assert plugin.brain.cruise_skipped_count == 1
            usage = await svc.store.usage()
            proactive = next(lane for lane in usage["lanes"] if lane["lane"] == "proactive")
            assert proactive["amount"] > 0


async def test_mc_play_brain_no_replan_skip_emergency_retreat_and_receipt_checks() -> None:
    dispatched: list[dict[str, Any]] = []
    generate_calls = 0
    bridge_outcome: list[Any] = []
    screen_responses: list[dict[str, Any]] = []

    async def _fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        if bridge_outcome:
            nxt = bridge_outcome.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return {"ok": True, "accepted": True}

    async def _fake_screen(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return screen_responses.pop(0)

    async def _fake_generate(*_args: Any, **_kwargs: Any) -> str:
        nonlocal generate_calls
        generate_calls += 1
        return "{}"

    plugin = make_unit_mc_plugin(
        brain_config=McBrainConfig(
            chat_debounce_seconds=0.01,
            chat_cooldown_seconds=0.01,
            cruise_interval_seconds=300.0,
            solo_cruise_interval_seconds=300.0,
        ),
        bridge=_fake_bridge,
        budget=allow_budget,
        screen=_fake_screen,
        generate=_fake_generate,
    )
    plugin.apply_snapshot(
        connected_snapshot(
            health=20.0,
            food=20.0,
            combat_mode="guard",
            guard_target="M1haiier",
            nearby_players=["M1haiier"],
        )
    )

    try:
        # 1. Confident should_replan=False skips Layer 2 even when stance reflects ongoing gather.
        screen_responses.append(
            make_cruise_gate_response(
                should_replan=False,
                stance="gather",
                replan_noul=0.1,
                replan_confidence=0.9,
                stance_confidence=0.85,
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert generate_calls == 0
        assert dispatched == []
        assert plugin.brain.cruise_skipped_count == 1
        assert plugin.status_dict()["brain"]["brain_last_reason"] == "cruise_gate:no_replan"

        # 2. High-confidence emergency retreat_eat overrides should_replan=False and switches evade.
        screen_responses.append(
            make_cruise_gate_response(
                should_replan=False,
                stance="retreat_eat",
                replan_noul=0.2,
                replan_confidence=0.8,
                stance_confidence=0.88,
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert generate_calls == 0
        assert dispatched == [{"action_type": "evade"}]
        assert plugin.brain.layer1_routed_count == 1

        # 3. Chat intent guard rejected (ok=False, player_not_allowed) MUST NOT announce success.
        dispatched.clear()
        routed_before = plugin.brain.layer1_routed_count
        bridge_outcome.append({"ok": False, "accepted": False, "reason": "player_not_allowed"})
        screen_responses.append(
            make_chat_intent_response("guard_player", confidence=0.92, confident=True)
        )
        plugin.brain.on_milestone("mc_player_chat", {"player": "Stranger", "message": "保护我"})
        await plugin.brain._execute_cycle("player_chat")
        assert generate_calls == 0
        assert dispatched == [{"action_type": "guard", "target_player": "Stranger"}]
        assert plugin.brain.layer1_routed_count == routed_before
        assert (
            plugin.status_dict()["brain"]["brain_last_reason"]
            == "chat_intent:guard_rejected:player_not_allowed"
        )

        # 4. Chat intent evade transport error (res is None) MUST NOT announce success.
        dispatched.clear()
        bridge_outcome.append(PluginRpcError("node_disconnected", "offline"))
        screen_responses.append(
            make_chat_intent_response("evade_retreat", confidence=0.9, confident=True)
        )
        plugin.brain.on_milestone("mc_player_chat", {"player": "M1haiier", "message": "别打怪了"})
        await plugin.brain._execute_cycle("player_chat")
        assert generate_calls == 0
        assert dispatched == [{"action_type": "evade"}]
        assert plugin.brain.layer1_routed_count == routed_before
        assert (
            plugin.status_dict()["brain"]["brain_last_reason"]
            == "chat_intent:evade_rejected:dispatch_rejected"
        )
    finally:
        await plugin.close()


async def test_cruise_gate_retreat_eat_escalates_when_evading_with_zero_food() -> None:
    clock_now = [1000.0]
    dispatched: list[dict[str, Any]] = []
    generate_calls = 0

    async def fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "mc.dispatch_goal":
            dispatched.append(dict(params))
        return {"ok": True, "accepted": True}

    async def fake_screen(_payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return make_cruise_gate_response(
            should_replan=True,
            stance="retreat_eat",
            replan_noul=0.9,
            replan_confidence=0.9,
            stance_confidence=0.92,
        )

    async def fake_generate(_scene: str, _payload: dict[str, Any], **_kw: Any) -> str:
        nonlocal generate_calls
        generate_calls += 1
        return json.dumps(
            {
                "action": "gather",
                "block_type": "oak_log",
                "count": 3,
                "reason": "没有食物且白天安全，先砍木头做工具",
            },
            ensure_ascii=False,
        )

    plugin = make_unit_mc_plugin(
        clock=lambda: clock_now[0],
        bridge=fake_bridge,
        budget=allow_budget,
        screen=fake_screen,
        generate=fake_generate,
    )

    try:
        # 1. Daytime, already in evade, low HP, 0 food, no hostiles -> MUST escalate to Layer 2.
        plugin.apply_snapshot(
            connected_snapshot(
                health=5.3,
                food=17,
                time_of_day="day",
                combat_mode="evade",
                inventory_summary=[],
                nearby_entities=[],
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert generate_calls == 1
        assert dispatched[-1]["action_type"] == "gather"

        # 2. Same evade state WITH ready food -> Layer 1 handles retreat_eat without waking Layer 2.
        dispatched.clear()
        plugin.apply_snapshot(
            connected_snapshot(
                health=5.3,
                food=14,
                time_of_day="day",
                combat_mode="evade",
                inventory_summary=["bread:3"],
                nearby_entities=[],
            )
        )
        await plugin.brain._execute_cycle("cruise")
        assert generate_calls == 1
        assert plugin.status_dict()["brain"]["brain_last_reason"] == "cruise_gate:retreat_eat"
    finally:
        await plugin.close()
