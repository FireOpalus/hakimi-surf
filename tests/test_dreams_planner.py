"""Wake settlement and both existing planner consumers, without forcing a replan."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from hakimi.bot_server import untrusted_input
from hakimi.config import Settings
from hakimi.dreams.composer import compose
from hakimi.dreams.engine import DreamEngine
from hakimi.dreams.types import DreamSettings
from hakimi.gemini import GeminiGateway
from hakimi.gemini_wire import LIFE_PLAN_INSTRUCTION, WireLifePlan
from hakimi.life_defaults import fallback_plan
from hakimi.provider_routing import ProviderRoutingConfig
from hakimi.service import Service
from tests.test_dreams import NIGHT, WAKE, dream_app, seed
from tests.test_gemini_cache_control import _gc_json_response
from tests.test_provider_routing_and_vertex import _client_pair, _close_clients
from tests.test_sdk_contract import decision_response, interaction_response


async def _wake_state(svc: Service) -> list[Any]:
    return [
        tuple(await svc.store.one(f"SELECT * FROM {name}"))
        for name in ("world_state", "world_rhythm", "world_day_rest", "world_social_battery")
    ]


async def test_once_only_repeated_wake_reads_ttl_and_delete(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hakimi.dreams.engine.draw_slot", lambda slot, policy: True)
    async with dream_app(settings) as app:
        svc = app.state.service
        engine = svc.dreams
        assert not await engine.tick(NIGHT)
        entry = await engine.tick(NIGHT + 1200)
        assert entry
        draft = await engine.journal.detail(entry, WAKE)
        before = await _wake_state(svc)
        assert not await engine.inspiration(WAKE - 1)
        await asyncio.gather(engine.tick(WAKE), engine.tick(WAKE), engine.inspiration(WAKE))
        after = await svc.store.one("SELECT settled_at,afterglow_until FROM dream_entries")
        assert tuple(after) == pytest.approx((WAKE, WAKE + 900), abs=0.01)
        assert await DreamEngine(svc).inspiration(WAKE + 8) == {
            "reality": "fiction",
            "mood": draft["mood"],
            "theme": draft["theme"],
        }
        assert not await engine.inspiration(WAKE + 901)
        await engine.tick(WAKE + 1200)
        assert after == await svc.store.one("SELECT settled_at,afterglow_until FROM dream_entries")
        assert before == await _wake_state(svc)
        for table in (
            "scheduled_intents",
            "global_events",
            "roaming_events",
            "event_ledger",
            "memory",
            "jobs",
            "outbox",
        ):
            assert not await svc.store.one(f"SELECT 1 FROM {table}")
        assert not svc.ai.calls
        await engine.journal.delete(entry)
        assert not await engine.inspiration(WAKE + 10)


@pytest.mark.parametrize(
    "block",
    [
        "UPDATE world_state SET mood='excited'",
        "UPDATE world_state SET current_module='minecraft'",
        "UPDATE world_social_battery SET active_turns=1",
        f"UPDATE world_rhythm SET mood_until={WAKE + 50}",
        f"UPDATE world_rhythm SET bili_until={WAKE + 50}",
        "DELETE FROM world_rhythm",
        "disabled",
        "late",
    ],
)
async def test_busy_strong_mood_or_missed_wake_never_replayed(
    settings: Settings, block: str
) -> None:
    async with dream_app(settings) as app:
        svc = app.state.service
        engine = svc.dreams
        await seed(engine.journal, WAKE - 3600)
        ts = WAKE
        if block == "disabled":
            await engine.journal.save(DreamSettings(afterglow=False), 0, WAKE - 10)
        elif block == "late":
            ts += 1201
        else:
            await svc.store.db.execute(block)
        assert not await engine.inspiration(ts)
        row = await svc.store.one("SELECT settled_at,afterglow_until FROM dream_entries")
        assert row[0] is not None and row[1] is None
        await svc.store.db.execute("UPDATE world_state SET mood='calm',current_module='idle'")
        await svc.store.db.execute("UPDATE world_social_battery SET active_turns=0")
        if block == "disabled":
            await engine.journal.save(DreamSettings(), 1, WAKE + 1)
        assert not await engine.inspiration(WAKE + 60)


async def test_planning_snapshot_to_real_ai_input_and_local_fallback(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with dream_app(settings) as app:
        svc = app.state.service
        planner = svc.life_engine.planner
        await svc.store.db.execute("UPDATE world_rhythm SET settled=?", (WAKE - 1,))
        draft = compose(991)
        entry = await seed(svc.dreams.journal, WAKE - 3600, draft=draft)
        preflight, stop = await planner._preflight_plan_gate(WAKE, automatic=False)
        assert preflight and not stop
        snapshot = await planner._collect_planning_snapshot(WAKE, preflight)
        hint = {"reality": "fiction", "mood": draft.mood, "theme": draft.theme}
        assert snapshot.planner_payload["current_world_state"]["dream_hint"] == hint
        assert all(
            s in LIFE_PLAN_INSTRUCTION for s in ("dream_hint", "fiction", "theme", draft.theme)
        )
        # Use the ordinary planner, through the exact payload passed to Service.ai.
        await planner._generate_llm_or_fallback_plan(
            WAKE,
            run_id="plan-test",
            morning=True,
            thinking_level="medium",
            planner_funded=True,
            snapshot=snapshot,
        )
        call = next(c for c in svc.ai.calls if c[0] == "generate")
        assert call[1]["current_world_state"]["dream_hint"] == hint
        assert call[3]["life_plan"] is True
        assert (
            draft.body not in str(call) and draft.title not in str(call) and entry not in str(call)
        )
        with monkeypatch.context() as patch:
            patch.setattr(svc.modules, "active", Mock(return_value=[]))
            plan, source, _ = await planner._generate_llm_or_fallback_plan(
                WAKE,
                run_id="plan-test",
                morning=True,
                thinking_level="medium",
                planner_funded=False,
                snapshot=snapshot,
            )
            assert source == "local_fallback"
            assert plan.mood == draft.mood and plan.current_module == "idle"
            assert not (
                plan.intents or plan.ledger_posts or plan.agenda_changes or plan.mood_longnick
            )
        # A checkpoint, pending agenda or active session wins, with no extra scheduling signal.
        preflight.checkpoint = {"prepared": True}
        second = await planner._collect_planning_snapshot(WAKE, preflight)
        assert "dream_hint" not in second.planner_payload["current_world_state"]
        assert second.signature == snapshot.signature
        preflight.checkpoint = None
        with monkeypatch.context() as patch:
            patch.setattr(
                planner, "_near_horizon_summary", AsyncMock(return_value={"has_pending": True})
            )
            pending = await planner._collect_planning_snapshot(WAKE, preflight)
            assert "dream_hint" not in pending.planner_payload["current_world_state"]
        with monkeypatch.context() as patch:
            patch.setattr(
                svc.life_engine,
                "active_session_exit",
                Mock(
                    return_value=(
                        "bilibili_surf",
                        SimpleNamespace(name="leave"),
                    )
                ),
            )
            active = await planner._collect_planning_snapshot(WAKE, preflight)
            assert "dream_hint" not in active.planner_payload["current_world_state"]


@pytest.mark.parametrize("vertex", [False, True])
async def test_hint_survives_full_planner_sdk_serialization(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, vertex: bool
) -> None:
    calls: list[dict[str, Any]] = []
    answer = WireLifePlan(current_module="idle", focus_level="LOW", mood="creative")

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        calls.append(json.loads(request.content))
        if "generatecontent" in request.url.path.lower():
            return httpx.Response(200, json=_gc_json_response(answer.model_dump_json()))
        response = interaction_response()
        response["steps"][0]["content"][0]["text"] = answer.model_dump_json()
        return httpx.Response(200, json=response)

    async with dream_app(settings) as app:
        svc: Service = app.state.service
        await svc.store.db.execute("UPDATE world_rhythm SET settled=?", (WAKE - 1,))
        draft = compose(12, style="上色", kind="wish")
        assert draft
        entry = await seed(svc.dreams.journal, WAKE - 3600, draft=draft)
        planner = svc.life_engine.planner
        preflight, stop = await planner._preflight_plan_gate(WAKE, automatic=False)
        assert preflight and not stop
        snapshot = await planner._collect_planning_snapshot(WAKE, preflight)
        clients, transports = _client_pair(reply)
        v, others, extra = _client_pair(reply, vertex=True)
        gateway = GeminiGateway(svc.s, svc.store, *clients, vertex_chat_client=v)
        try:
            await gateway.routing.set_config(
                ProviderRoutingConfig(
                    vertex_enabled=vertex,
                    vertex_protocol="generate_content",
                    vertex_fallback_to_gemini=False,
                )
            )
            with monkeypatch.context() as patch:
                patch.setattr(svc, "ai", gateway)
                plan, source, _ = await planner._generate_llm_or_fallback_plan(
                    WAKE,
                    run_id="wire-dream",
                    morning=True,
                    thinking_level="medium",
                    planner_funded=True,
                    snapshot=snapshot,
                )
        finally:
            await gateway.close()
            await _close_clients([*clients, *others], transports + extra)
        assert source == "llm" and plan == answer
        (wire,) = calls
        if vertex:
            system = wire["systemInstruction"]["parts"][0]["text"]
            payload = wire["contents"][0]["parts"][0]["text"]
        else:
            system = wire["system_instruction"]
            payload = wire["input"]
        assert LIFE_PLAN_INSTRUCTION in system
        expected = {
            k: v for k, v in snapshot.planner_payload.items() if k != "desktop_active_recently"
        }
        assert expected["current_world_state"]["dream_hint"] == {
            "mood": draft.mood,
            "theme": "painting",
            "reality": "fiction",
        }
        assert payload == untrusted_input(expected)
        assert all(
            secret not in payload for secret in (entry, draft.title, draft.body, draft.world)
        )
        assert not await svc.store.one("SELECT 1 FROM dream_passes")


async def test_fallback_does_not_disclose_hint_to_modules_or_skip_limits() -> None:
    hint = {"reality": "fiction", "mood": "cozy"}
    context = {"current_world_state": {"dream_hint": hint}}
    module = SimpleNamespace(
        module_id="test",
        local_focus=Mock(return_value=("LOW", "focused")),
        local_activity=Mock(
            return_value=SimpleNamespace(
                priority=1,
                intent={"action_name": "limited"},
                one_outstanding=False,
            )
        ),
    )
    check = AsyncMock(return_value=False)
    engine = SimpleNamespace(
        config=object(),
        gatekeeper=SimpleNamespace(daily_limit_allows=check),
        service=SimpleNamespace(modules=SimpleNamespace(active=Mock(return_value=[module]))),
    )
    when = SimpleNamespace(hour=8)
    plan = await fallback_plan(engine, context, when, WAKE, {"limited"}, False)
    assert plan.mood == "focused" and not plan.intents
    check.assert_awaited_once()
    for fn in (module.local_focus, module.local_activity):
        assert "dream_hint" not in fn.call_args.args[0]["current_world_state"]
    assert context["current_world_state"]["dream_hint"] == hint


async def test_live_idle_theme_changes_offline_plan_only_without_business(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with dream_app(settings) as app:
        svc = app.state.service
        planner = svc.life_engine.planner
        await svc.store.db.execute("UPDATE world_rhythm SET settled=?", (WAKE - 1,))
        draft = compose(7, style="寻路", kind="daily")
        assert draft and draft.mood == "curious" and draft.theme == "architecture"
        await seed(svc.dreams.journal, WAKE - 3600, draft=draft)
        preflight, _ = await planner._preflight_plan_gate(WAKE, automatic=False)
        snapshot = await planner._collect_planning_snapshot(WAKE, preflight)
        hint = snapshot.planner_payload["current_world_state"]["dream_hint"]
        assert hint == {"theme": "architecture", "mood": "curious", "reality": "fiction"}
        with monkeypatch.context() as patch:
            patch.setattr(svc.modules, "active", Mock(return_value=[]))
            plan, source, _ = await planner._generate_llm_or_fallback_plan(
                WAKE,
                run_id="test",
                morning=True,
                thinking_level="medium",
                planner_funded=False,
                snapshot=snapshot,
            )
            assert source == "local_fallback" and plan.mood == "creative"
            assert plan.current_module == "idle" and plan.focus_level == "LOW"
            assert not any(
                (
                    plan.intents,
                    plan.ledger_posts,
                    plan.ledger_consumes,
                    plan.agenda_changes,
                    plan.mood_longnick,
                    plan.rest_minutes,
                )
            )
        with monkeypatch.context() as patch:
            patch.setattr(
                planner.ledger, "planner_state", AsyncMock(return_value=([], "", WAKE + 100))
            )
            blocked = await planner._collect_planning_snapshot(WAKE, preflight)
            assert "dream_hint" not in blocked.planner_payload["current_world_state"]
        await svc.store.db.execute(
            "INSERT INTO scheduled_intents(id,created_at,execute_after,expire_at,target_module,"
            "action_type,status) VALUES('later',?,?,?,'minecraft','play','pending')",
            (WAKE, WAKE + 5 * 3600, WAKE + 8 * 3600),
        )
        assert not await svc.dreams.inspiration(WAKE + 1)
        assert not svc.ai.calls


async def test_offline_inspiration_never_reorders_real_choices() -> None:
    def module(name: str, priority: int) -> SimpleNamespace:
        return SimpleNamespace(
            module_id=name,
            local_focus=Mock(return_value=None),
            local_activity=Mock(
                return_value=SimpleNamespace(
                    priority=priority,
                    one_outstanding=False,
                    focus=("MEDIUM", "focused"),
                    intent={"action_name": name, "intent_note": "正常任务"},
                )
            ),
        )

    high = module("normal", 50)
    weak = module("painting", 1)
    check = AsyncMock(return_value=True)
    engine = SimpleNamespace(
        config=object(),
        gatekeeper=SimpleNamespace(daily_limit_allows=check),
        service=SimpleNamespace(modules=SimpleNamespace(active=lambda: [weak, high])),
    )
    hint = {"reality": "fiction", "theme": "painting", "mood": "curious"}
    args = SimpleNamespace(hour=8), WAKE, {"normal", "painting"}, False
    base = await fallback_plan(engine, {"current_world_state": {}}, *args)
    projected = await fallback_plan(engine, {"current_world_state": {"dream_hint": hint}}, *args)
    assert base == projected and base.intents[0].action_name == "normal"
    assert check.await_count == 2
