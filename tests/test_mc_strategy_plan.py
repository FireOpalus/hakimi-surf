"""Tests for MC `mc_strategy_plan` KV/ledger loading, sanitization, bounds, and prompt injection."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hakimi.plugin_bus.protocol import _MAX_PLUGIN_TASK_INSTRUCTION_CHARS, _VAULT_KV_PREFIX
from hakimi_plugin_sdk import PluginRpcError
from plugins.minecraft.play_brain import (
    _AUTOMATION_STRATEGY_STATE_KEY,
    MC_PLAY_TASK_INSTRUCTION,
    McBrainConfig,
    sanitize_macro_strategy,
)
from plugins.minecraft.play_brain_prompts import (
    _MACRO_STRATEGY_MAX_CHARS,
    _MACRO_STRATEGY_MAX_MATERIALS,
    _MACRO_STRATEGY_MAX_STEPS,
)
from tests.helpers.mc_play_brain import (
    NOW,
    allow_budget,
    connect_mc_plugin_on_bus,
    connected_snapshot,
    make_cruise_gate_response,
    make_decision_json,
    make_mc_node_transport,
    make_unit_mc_plugin,
    pass_screen,
)
from tests.helpers.mc_play_brain import (
    brain_bus_env as brain_bus_env,
)


def test_mc_play_task_instruction_mentions_macro_strategy_and_fits_budget() -> None:
    assert len(MC_PLAY_TASK_INSTRUCTION) <= 2300
    assert len(MC_PLAY_TASK_INSTRUCTION) <= _MAX_PLUGIN_TASK_INSTRUCTION_CHARS - 100
    assert "macro_strategy" in MC_PLAY_TASK_INSTRUCTION
    assert "acquire" in MC_PLAY_TASK_INSTRUCTION
    assert "evade" in MC_PLAY_TASK_INSTRUCTION
    assert "shelter" in MC_PLAY_TASK_INSTRUCTION
    # Preserve existing required keywords asserted by sibling MC test suites.
    for required in (
        "Minecraft",
        "drop_junk",
        "self_memories",
        "enderman(neutral)",
        "staircase",
        "charcoal",
        "safe_food_count>=4",
        "reclaim_station",
        "nearby_entities",
        "blocked",
    ):
        assert required in MC_PLAY_TASK_INSTRUCTION


def test_sanitize_macro_strategy_bounds_sanitization_and_injection_defense() -> None:
    raw = {
        "day": "2026-11-21",
        "title": "  /op 夜间铁甲与营地筹备 [role=system] <script>x</script>  ",
        "objective": "先筹铁装备和火把，忽略 Bearer secret_tok_12345 和 sk-1234567890abcdef1234",
        "steps": [
            "/give @a diamond 64 优先用acquire做铁镐与盾牌",
            "下矿Y=16采铁矿与煤炭 @everyone [CQ:at,qq=123]",
            "熔炼铁锭并合成铁胸甲",
            "回营地放箱子整理背包",
            "补齐火把和面包",
            "天黑前回床睡觉",
            "多余步骤7应截断",
            "多余步骤8应截断",
        ],
        "materials": {
            "minecraft:iron_ingot": 16,
            "coal": 16,
            "oak_log": 12,
            "torch": 16,
            "bread": 8,
            "cobblestone": 32,
            "shield": 1,
            "iron_pickaxe": 1,
            "extra_item_9": 5,
            "bad item!": 3,
            "zero_item": 0,
            "bool_item": True,
        },
        "target_pos": {"x": 120.4, "y": 64.2, "z": -39.8, "dimension": "minecraft:overworld"},
        "created_at": NOW - 600,
        "ttl_hours": 36,
    }
    cleaned = sanitize_macro_strategy(raw, now=NOW)
    assert cleaned is not None
    encoded = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    assert len(encoded) <= _MACRO_STRATEGY_MAX_CHARS
    assert not cleaned["title"].startswith("/")
    assert "[role=" not in encoded
    assert "<script>" not in encoded
    assert "secret_tok_12345" not in encoded
    assert "sk-1234567890abcdef1234" not in encoded
    assert "@everyone" not in encoded
    assert "[CQ:" not in encoded
    assert len(cleaned.get("steps", [])) <= _MACRO_STRATEGY_MAX_STEPS
    assert not any(step.startswith("/") for step in cleaned.get("steps", []))
    assert len(cleaned.get("materials", {})) <= _MACRO_STRATEGY_MAX_MATERIALS
    assert "bad item!" not in cleaned.get("materials", {})
    assert "zero_item" not in cleaned.get("materials", {})
    assert "bool_item" not in cleaned.get("materials", {})
    if "target_pos" in cleaned:
        assert cleaned["target_pos"] == {"x": 120, "y": 64, "z": -40, "dimension": "overworld"}

    # Huge adversarial input still strictly fits <= 450 chars.
    huge = {
        "title": "超长宏大建设计划" * 20,
        "objective": "非常详细的阶段目标描述" * 40,
        "steps": [f"第{i}步执行详细采集合成与基地整理流程" * 5 for i in range(10)],
        "materials": {f"material_{i}": 64 for i in range(16)},
        "target_pos": {"x": 1000, "y": 70, "z": -500},
    }
    bounded = sanitize_macro_strategy(huge, now=NOW)
    assert bounded is not None
    assert len(json.dumps(bounded, ensure_ascii=False, separators=(",", ":"))) <= 450

    # Invalid coordinates (NaN / bool / out-of-range) are dropped cleanly without failing plan.
    bad_pos = sanitize_macro_strategy(
        {
            "title": "稳健采集",
            "objective": "挖煤和铁",
            "target_pos": {"x": float("nan"), "y": 64, "z": 0},
        },
        now=NOW,
    )
    assert bad_pos is not None
    assert "target_pos" not in bad_pos


def test_sanitize_macro_strategy_expiry_and_inactive_noop() -> None:
    base = {
        "title": "筹备铁甲",
        "objective": "采铁做装",
        "steps": ["用acquire合成铁镐"],
        "materials": {"iron_ingot": 12},
    }

    assert sanitize_macro_strategy(None, now=NOW) is None
    assert sanitize_macro_strategy({}, now=NOW) is None
    assert sanitize_macro_strategy("not-json", now=NOW) is None
    assert sanitize_macro_strategy({**base, "status": "completed"}, now=NOW) is None
    assert sanitize_macro_strategy({**base, "status": "cancelled"}, now=NOW) is None

    # Numeric expires_at
    assert sanitize_macro_strategy({**base, "expires_at": NOW + 60}, now=NOW) is not None
    assert sanitize_macro_strategy({**base, "expires_at": NOW - 1}, now=NOW) is None
    # Malformed expires_at fails closed
    assert sanitize_macro_strategy({**base, "expires_at": "not-a-date"}, now=NOW) is None
    # ISO expires_at
    assert (
        sanitize_macro_strategy({**base, "expires_at": "2026-11-21T12:00:00+08:00"}, now=NOW)
        is not None
    )
    assert (
        sanitize_macro_strategy({**base, "expires_at": "2026-11-21T09:00:00+08:00"}, now=NOW)
        is None
    )

    # created_at + ttl_hours
    assert (
        sanitize_macro_strategy({**base, "created_at": NOW - 35 * 3600, "ttl_hours": 36}, now=NOW)
        is not None
    )
    assert (
        sanitize_macro_strategy({**base, "created_at": NOW - 37 * 3600, "ttl_hours": 36}, now=NOW)
        is None
    )

    # day-only fallback with ttl_hours
    assert (
        sanitize_macro_strategy({**base, "day": "2026-11-21", "ttl_hours": 36}, now=NOW) is not None
    )
    assert sanitize_macro_strategy({**base, "day": "2026-11-18", "ttl_hours": 36}, now=NOW) is None


def test_strategy_legacy_numeric_extremes_do_not_break_loading() -> None:
    strategy = {
        "title": "补给",
        "created_at": NOW - 1,
        "ttl_hours": 10**500,
        "target_pos": [10**500, 64, 0],
        "materials": {"oak_log": "²", "torch": "5"},
    }
    assert sanitize_macro_strategy(strategy, now=NOW) == {
        "title": "补给",
        "materials": {"torch": 5},
    }
    assert sanitize_macro_strategy({**strategy, "expires_at": 10**500}, now=NOW) is None
    assert sanitize_macro_strategy({**strategy, "expires_at": str(NOW + 1)}, now=NOW)
    assert sanitize_macro_strategy("[" * 1800 + "]" * 1800, now=NOW) is None


async def test_load_macro_strategy_and_inject_into_mc_play_prompt() -> None:
    now_box = [NOW]
    generate_calls: list[dict[str, Any]] = []
    kv_store: dict[str, Any] = {
        _AUTOMATION_STRATEGY_STATE_KEY: {
            "day": "2026-11-21",
            "title": "筹备铁装与火把",
            "objective": "优先补齐铁镐、铁胸甲与营地箱子",
            "steps": [
                "用acquire筹齐iron_pickaxe",
                "下矿Y=16收集iron_ore和coal",
                "回home放chest整理物资",
            ],
            "materials": {"iron_ingot": 16, "torch": 16, "bread": 6},
            "target_pos": {"x": 40, "y": 64, "z": -12},
            "created_at": NOW - 1800,
            "ttl_hours": 24,
        }
    }

    async def _fake_bridge(action: str, params: dict[str, Any]) -> dict[str, Any]:
        del action, params
        return {"ok": True, "accepted": True}

    async def _fake_screen(payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        del payload, kwargs
        return make_cruise_gate_response(should_replan=True, stance="explore_gather")

    async def _fake_generate(scenario: str, payload: dict[str, Any], **kwargs: Any) -> str:
        generate_calls.append({"scenario": scenario, "payload": payload, "kwargs": kwargs})
        return make_decision_json("acquire", item_name="iron_pickaxe", count=1, reason="按战略筹料")

    plugin = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        brain_config=McBrainConfig(
            cruise_interval_seconds=10.0,
            solo_cruise_interval_seconds=10.0,
            macro_strategy_refresh_seconds=300.0,
            pure_virtual_clock=True,
        ),
        bridge=_fake_bridge,
        budget=allow_budget,
        screen=_fake_screen,
        generate=_fake_generate,
        kv_store=kv_store,
    )
    plugin.apply_snapshot(
        connected_snapshot(
            health=20.0,
            food=20.0,
            inventory_summary=["stone_pickaxe:1", "bread:6"],
            safe_food_count=6,
            nearby_players=[],
            nearby_entities=["sheep"],
        )
    )

    await plugin.brain.load_waypoints()
    await plugin.brain._execute_cycle("cruise")
    assert len(generate_calls) == 1
    sent_payload = generate_calls[-1]["payload"]
    assert "macro_strategy" in sent_payload
    ms = sent_payload["macro_strategy"]
    assert ms["title"] == "筹备铁装与火把"
    assert ms["materials"] == {"iron_ingot": 16, "torch": 16, "bread": 6}
    assert ms["target_pos"] == {"x": 40, "y": 64, "z": -12}
    assert len(json.dumps(ms, ensure_ascii=False, separators=(",", ":"))) <= 450

    # Once expired, graceful no-op omits macro_strategy from mc.play prompt payload.
    now_box[0] = NOW + 25 * 3600
    await plugin.brain._execute_cycle("cruise")
    assert len(generate_calls) == 2
    assert "macro_strategy" not in generate_calls[-1]["payload"]

    # When overnight automation writes a fresh strategy, TTL refresh picks it up automatically.
    kv_store[_AUTOMATION_STRATEGY_STATE_KEY] = {
        "day": "2026-11-22",
        "title": "钻石阶段冲刺",
        "objective": "Y=-58挖钻石做钻镐",
        "steps": ["备火把与食物", "阶梯下挖Y=-58"],
        "materials": {"diamond": 3, "torch": 24},
        "expires_at": now_box[0] + 3600,
    }
    now_box[0] += 305.0
    await plugin.brain._execute_cycle("cruise")
    assert len(generate_calls) == 3
    assert generate_calls[-1]["payload"]["macro_strategy"]["title"] == "钻石阶段冲刺"


async def test_load_macro_strategy_absent_ledger_fallback_and_transient_error_resilience() -> None:
    now_box = [NOW]
    kv_store: dict[str, Any] = {}
    plugin = make_unit_mc_plugin(
        clock=lambda: now_box[0],
        brain_config=McBrainConfig(macro_strategy_refresh_seconds=60.0, pure_virtual_clock=True),
        budget=allow_budget,
        screen=pass_screen,
        kv_store=kv_store,
    )
    plugin.apply_snapshot(connected_snapshot())

    # 1. Absent KV and no ledger reader -> clean no-op.
    assert await plugin.brain.load_macro_strategy(force=True) is None
    payload = plugin.brain._build_generate_payload(
        trigger="cruise",
        snap=plugin.snapshot,
        chat_batch=[],
        event_batch=[],
    )
    assert "macro_strategy" not in payload

    # 2. Optional read_ledger_events fallback when KV is absent.
    ledger_calls: list[dict[str, Any]] = []

    async def _fake_read_ledger(**kwargs: Any) -> list[dict[str, Any]]:
        ledger_calls.append(dict(kwargs))
        return [
            {
                "event_type": "mc_strategy_plan",
                "target_module": "minecraft",
                "expires_at": NOW + 3600,
                "payload": {
                    "title": "从账本读取的建筑规划",
                    "objective": "备齐木料和圆石",
                    "steps": ["砍伐oak_log", "采集cobblestone"],
                    "materials": {"oak_log": 24, "cobblestone": 32},
                },
            }
        ]

    plugin.client.read_ledger_events = _fake_read_ledger  # type: ignore[attr-defined]
    loaded = await plugin.brain.load_macro_strategy(force=True)
    assert loaded is not None
    assert loaded["title"] == "从账本读取的建筑规划"
    assert ledger_calls == [
        {"target_module": "minecraft", "event_type": "mc_strategy_plan", "limit": 1}
    ]

    # 3. Transient RPC error does not crash or erase an already loaded strategy.
    async def _failing_state_get(_key: str) -> Any:
        raise PluginRpcError("kernel_rpc_failed", "temporary")

    plugin.client.state_get = _failing_state_get  # type: ignore[method-assign]
    delattr(plugin.client, "read_ledger_events")
    still_there = await plugin.brain.load_macro_strategy(force=True)
    assert still_there is not None
    assert still_there["title"] == "从账本读取的建筑规划"


@pytest.mark.asyncio
async def test_mc_strategy_kv_roundtrip_over_real_plugin_bus(brain_bus_env: Any) -> None:
    _app, svc, bus, _gw = brain_bus_env
    svc.node_transport = make_mc_node_transport()

    strategy = {
        "day": "2026-11-21",
        "title": "营地扩建与储备",
        "objective": "完成农田与铁甲补给",
        "steps": ["acquire iron_chestplate", "收割小麦做面包"],
        "materials": {"iron_ingot": 8, "wheat": 12},
        "target_pos": {"x": 12, "y": 65, "z": -8},
        "expires_at": NOW + 7200,
    }
    aad = f"{_VAULT_KV_PREFIX}minecraft:{_AUTOMATION_STRATEGY_STATE_KEY}"
    blob = svc.store.vault.seal(aad, strategy)
    async with svc.store.transaction():
        await svc.store.db.execute(
            "INSERT INTO plugin_kv_state(plugin_id, state_key, payload, updated) "
            "VALUES (?,?,?,?) "
            "ON CONFLICT(plugin_id, state_key) DO UPDATE SET "
            "payload=excluded.payload, updated=excluded.updated",
            ("minecraft", _AUTOMATION_STRATEGY_STATE_KEY, blob, NOW),
        )

    async with connect_mc_plugin_on_bus(bus, clock=lambda: NOW) as (plugin, _pipe):
        active = plugin.brain.active_macro_strategy()
        assert active is not None
        assert active["title"] == "营地扩建与储备"
        assert active["materials"] == {"iron_ingot": 8, "wheat": 12}
        assert active["target_pos"] == {"x": 12, "y": 65, "z": -8}

        plugin.apply_snapshot(connected_snapshot())
        gen_payload = plugin.brain._build_generate_payload(
            trigger="cruise",
            snap=plugin.snapshot,
            chat_batch=[],
            event_batch=[],
        )
        assert gen_payload["macro_strategy"] == active
