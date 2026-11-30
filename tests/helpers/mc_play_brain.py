"""Shared fakes, builders, and fixtures for Minecraft play-brain tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.decision_templates import MC_CHAT_INTENT_TEMPLATE, MC_CRUISE_GATE_TEMPLATE
from hakimi.plugin_bus import PluginBus
from hakimi.plugin_kernel import PluginKernel
from plugins.minecraft.play_brain import McBrainConfig
from plugins.minecraft.plugin_main import MinecraftPlugin
from tests.test_admin import TOKEN
from tests.test_phase2_hotplug_plugins import _BiPipe
from tests.test_v20_p4_cross_module_mc import FakeNodeTransport

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 21, 10, 0, tzinfo=TZ).timestamp()

DEFAULT_WS_URL = "ws://127.0.0.1:12141/ws/plugin"
DEFAULT_TOKEN = "mc-tok"


def make_decision_json(action: str = "none", **overrides: Any) -> str:
    """Build a JSON-serialized McBrainDecision payload matching MC_PLAY_RESPONSE_SCHEMA."""
    payload: dict[str, Any] = {
        "say": "",
        "action": action,
        "target_player": "",
        "target_mob": "",
        "mode": "",
        "block_type": "",
        "item_name": "",
        "count": 0,
        "x": 0,
        "y": 0,
        "z": 0,
        "reason": "",
        "next_goal": "",
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


def make_cruise_gate_response(
    *,
    should_replan: bool,
    stance: str,
    replan_noul: float | None = None,
    replan_confidence: float = 0.9,
    replan_confident: bool = True,
    replan_type: str = "noul",
    stance_confidence: float = 0.9,
    stance_confident: bool = True,
    template: str | None = MC_CRUISE_GATE_TEMPLATE,
    include_probabilities: bool = True,
) -> dict[str, Any]:
    """Build a Layer 1 cruise-gate ai_screen response dict."""
    noul_val = replan_noul if replan_noul is not None else (0.9 if should_replan else 0.1)
    replan_entry: dict[str, Any] = {
        "type": replan_type,
        "noul": noul_val,
        "confidence": replan_confidence,
        "confident": replan_confident,
    }
    if replan_type == "noul":
        replan_entry["value"] = should_replan
    stance_entry: dict[str, Any] = {
        "type": "choice",
        "choice": stance,
        "confidence": stance_confidence,
        "confident": stance_confident,
    }
    if include_probabilities:
        stance_entry["probabilities"] = {stance: stance_confidence}
    result: dict[str, Any] = {
        "passed": True,
        "decisions": {
            "should_replan": replan_entry,
            "stance": stance_entry,
        },
    }
    if template is not None:
        result["template"] = template
    return result


def make_chat_intent_response(
    choice: str,
    *,
    confidence: float = 0.9,
    confident: bool = True,
    template: str = MC_CHAT_INTENT_TEMPLATE,
) -> dict[str, Any]:
    """Build a Layer 1 chat-intent ai_screen response dict."""
    return {
        "passed": True,
        "template": template,
        "decisions": {
            "chat_intent": {
                "type": "choice",
                "choice": choice,
                "confidence": confidence,
                "probabilities": {choice: confidence},
                "confident": confident,
            }
        },
    }


async def wait_until(predicate: Callable[[], Any], *, max_wait: float = 3.0) -> None:
    """Poll a predicate asynchronously until truthy or max_wait expires."""
    deadline = asyncio.get_running_loop().time() + max_wait
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("condition not met within max_wait")
        await asyncio.sleep(0.01)  # noqa: ASYNC110


async def allow_budget(_lane: str = "proactive") -> dict[str, Any]:
    """Default permissive ai_budget_check stub for unit tests."""
    return {"available": True, "hard_stop": False}


async def pass_screen(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    """Default passing ai_screen stub for unit tests."""
    return {"passed": True}


class BrainFakeGateway:
    """Minimal controllable gateway for PluginBus ai.screen / ai.generate tests."""

    def __init__(self) -> None:
        self.screen_calls: list[dict[str, Any]] = []
        self.generate_calls: list[dict[str, Any]] = []
        self.screen_error: Exception | None = None
        self.generate_error: Exception | None = None
        self.generate_reply: str = json.dumps(
            {
                "say": "收到啦喵~",
                "action": "none",
                "target_player": "",
                "block_type": "",
                "x": 0,
                "y": 0,
                "z": 0,
                "reason": "默认测试回应",
            },
            ensure_ascii=False,
        )

    async def screen(self, payload: dict[str, Any], subject: str, **kwargs: Any) -> str:
        self.screen_calls.append({"payload": payload, "subject": subject, "kwargs": kwargs})
        if self.screen_error is not None:
            raise self.screen_error
        return "chat"

    async def generate(self, payload: dict[str, Any], subject: str, **kwargs: Any) -> str:
        self.generate_calls.append({"payload": payload, "subject": subject, "kwargs": kwargs})
        if self.generate_error is not None:
            raise self.generate_error
        return self.generate_reply

    async def close(self) -> None:
        return None


@pytest.fixture
async def brain_bus_env(
    settings: Any,
) -> AsyncIterator[tuple[Any, Any, PluginBus, BrainFakeGateway]]:
    """Spin up a minimal app + PluginBus + BrainFakeGateway with local MC module unregistered."""
    s = settings.model_copy(
        update={
            "admin_token": SecretStr(TOKEN),
            "owner_qq_id": "20000",
        }
    )
    gw = BrainFakeGateway()
    app = create_app(s, gateway_factory=lambda *_: gw, start_workers=False)
    async with app.router.lifespan_context(app):
        svc = app.state.service
        if getattr(svc, "kernel", None) is None:
            svc.kernel = PluginKernel()
        svc.modules.unregister("minecraft")
        await svc.life_engine.initialize()
        bus: PluginBus = (
            getattr(svc, "plugin_bus", None) or svc.modules.systems["plugin_bus"].plugin_bus
        )
        yield app, svc, bus, gw


def connected_snapshot(**overrides: Any) -> dict[str, Any]:
    """Return a baseline connected Minecraft snapshot payload with optional overrides."""
    snap: dict[str, Any] = {
        "connected": True,
        "bridge_ready": True,
        "mc_enabled": True,
        "mc_configured": True,
        "paused": False,
        "dimension": "overworld",
        "pos": [0.0, 64.0, 0.0],
        "health": 20.0,
        "food": 20.0,
        "activity": "原地待命",
        "active_task": "",
        "nearby_entities": ["sheep"],
        "nearby_players": ["M1haiier"],
        "recent_chat_or_sign": "",
        "updated_at": NOW,
    }
    snap.update(overrides)
    return snap


def make_unit_mc_plugin(
    *,
    clock: Callable[[], float] | None = None,
    brain_config: McBrainConfig | None = None,
    bridge: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    budget: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    screen: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    generate: Callable[..., Awaitable[str]] | None = None,
    node_call: Callable[..., Awaitable[Any]] | None = None,
    emit_world_event: Callable[..., Awaitable[None]] | None = None,
    kv_store: dict[str, Any] | None = None,
    push_status: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    bridge_ready: bool = True,
    mark_client_connected: bool = False,
    ws_url: str = DEFAULT_WS_URL,
    token: str = DEFAULT_TOKEN,
) -> MinecraftPlugin:
    """Create a standalone MinecraftPlugin wired with fake callbacks for unit tests."""
    kwargs: dict[str, Any] = {
        "ws_url": ws_url,
        "token": token,
        "enable_brain": True,
    }
    if clock is not None:
        kwargs["clock"] = clock
    if brain_config is not None:
        kwargs["brain_config"] = brain_config
    plugin = MinecraftPlugin(**kwargs)
    if bridge is not None:
        plugin._call_bridge = bridge  # type: ignore[method-assign]
    if budget is not None:
        plugin.client.ai_budget_check = budget  # type: ignore[method-assign]
    if screen is not None:
        plugin.client.ai_screen = screen  # type: ignore[method-assign]
    if generate is not None:
        plugin.client.ai_generate = generate  # type: ignore[method-assign]
    if node_call is not None:
        plugin.client.node_call = node_call  # type: ignore[method-assign]
    if emit_world_event is not None:
        plugin.client.emit_world_event = emit_world_event  # type: ignore[method-assign]
    if kv_store is not None:

        async def _fake_state_set(key: str, value: Any) -> None:
            kv_store[key] = value

        async def _fake_state_get(key: str) -> Any:
            return kv_store.get(key)

        plugin.client.state_set = _fake_state_set  # type: ignore[method-assign]
        plugin.client.state_get = _fake_state_get  # type: ignore[method-assign]
        mark_client_connected = True
    if push_status is not None:
        plugin.client.push_status = push_status  # type: ignore[method-assign]
    if mark_client_connected:
        plugin.client._ws = object()  # type: ignore[attr-defined]
        plugin.client._connected = True  # type: ignore[attr-defined]
    plugin.bridge_ready = bridge_ready
    return plugin


@contextlib.asynccontextmanager
async def connect_mc_plugin_on_bus(
    bus: PluginBus,
    *,
    clock: Callable[[], float] | None = None,
    brain_config: McBrainConfig | None = None,
    wait_bridge_ready: bool = True,
    ws_url: str = DEFAULT_WS_URL,
) -> AsyncIterator[tuple[MinecraftPlugin, _BiPipe]]:
    """Register and connect a MinecraftPlugin over an in-memory PluginBus pipe."""
    token, _ = await bus.create_plugin(
        "minecraft",
        "Minecraft",
        ["actions", "sensors", "node_bridge", "thinking_scenes"],
        node_region="CN",
    )
    pipe = _BiPipe(bus, "minecraft")
    kwargs: dict[str, Any] = {
        "ws_url": ws_url,
        "token": token,
        "connect_factory": pipe.connect_factory,
        "enable_brain": True,
    }
    if clock is not None:
        kwargs["clock"] = clock
    if brain_config is not None:
        kwargs["brain_config"] = brain_config
    plugin = MinecraftPlugin(**kwargs)
    await plugin.client.start()
    try:
        assert await plugin.client.wait_connected(timeout=2.0)
        if wait_bridge_ready:
            await wait_until(lambda: plugin.bridge_ready is True)
        yield plugin, pipe
    finally:
        await plugin.close()
        await pipe.shutdown()


def make_mc_node_transport(
    *,
    status: dict[str, Any] | None = None,
    dispatch_goal: Any = None,
) -> FakeNodeTransport:
    """Create a FakeNodeTransport preloaded with default mc.status and dispatch responses."""
    nt = FakeNodeTransport(is_connected=True)
    nt.responses["mc.status"] = (
        status
        if status is not None
        else {
            "connected": False,
            "bridge_ready": True,
            "mc_enabled": True,
            "mc_configured": True,
            "paused": False,
        }
    )
    nt.responses["mc.dispatch_goal"] = (
        dispatch_goal
        if dispatch_goal is not None
        else {"ok": True, "accepted": True, "bridge_ready": True}
    )
    return nt
