"""Full-stack Tier-2 E2E Campaign Runner wiring hakimi-surf + McPlayBrain <-> Tier-1 Node."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.plugin_bus import PluginBus, RemoteModuleProxy
from hakimi.plugin_kernel import PluginKernel
from plugins.minecraft.play_brain import McBrainConfig
from plugins.minecraft.plugin_main import MinecraftPlugin
from tests.helpers.mc_play_brain import DEFAULT_WS_URL, wait_until
from tests.test_admin import TOKEN
from tests.test_phase2_hotplug_plugins import _BiPipe

from .sim_bridge import (
    NoExternalNetworkGuard,
    SimNodeTransport,
    SimServerProcess,
    SimWorldController,
)
from .simulated_engine import (
    ScriptedPolicyOverlay,
    SimulatedEngineGateway,
    SurvivalPolicyPlanner,
)

_TZ = ZoneInfo("Asia/Shanghai")
_BASE_TS = datetime(2026, 11, 21, 10, 0, tzinfo=_TZ).timestamp()


def fast_brain_config(**overrides: Any) -> McBrainConfig:
    """Return compressed `McBrainConfig` for deterministic <2s per-scenario E2E runs."""
    cfg = McBrainConfig(
        chat_debounce_seconds=0.02,
        chat_cooldown_seconds=0.04,
        event_cooldown_seconds=0.04,
        cruise_interval_seconds=0.08,
        solo_cruise_interval_seconds=0.10,
        evade_cruise_multiplier=1.5,
        sheltered_cruise_multiplier=2.0,
        initial_cruise_delay_seconds=0.03,
        chained_step_interval_seconds=0.05,
        solo_chained_step_interval_seconds=0.06,
        recovery_step_interval_seconds=0.06,
        solo_recovery_step_interval_seconds=0.08,
        threat_interrupt_interval_seconds=0.05,
        goto_auto_continue_interval_seconds=0.05,
        node_disconnect_grace_seconds=5.0,
        max_calls_per_10m=160,
    )
    for k, v in overrides.items():
        if hasattr(cfg, k):
            setattr(cfg, k, v)
    return cfg


class SimVirtualClock:
    """Controllable virtual wall clock injected into `MinecraftPlugin(clock=...)`."""

    def __init__(self, start: float = _BASE_TS) -> None:
        self.now: float = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += max(0.0, float(seconds))
        return self.now


class SimCampaignContext:
    """Handle passed into each S1..S10 scenario test."""

    def __init__(
        self,
        *,
        app: Any,
        service: Any,
        bus: PluginBus,
        plugin: MinecraftPlugin,
        gateway: SimulatedEngineGateway,
        transport: SimNodeTransport,
        controller: SimWorldController,
        clock: SimVirtualClock,
        egress_guard: NoExternalNetworkGuard,
    ) -> None:
        self.app = app
        self.service = service
        self.bus = bus
        self.plugin = plugin
        self.gateway = gateway
        self.transport = transport
        self.controller = controller
        self.clock = clock
        self.egress_guard = egress_guard
        self.last_world_state: dict[str, Any] = {}

    async def load_scenario(
        self,
        scenario: dict[str, Any],
        *,
        intent: str = "",
        connect: bool = True,
        runtime_timings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Reset Tier-1 Node world, sync snapshot into plugin, and set `session_intent`."""
        self.gateway.reset_metrics()
        self.transport.calls.clear()
        self.transport.events.clear()
        self.transport.inject_timeout_calls = 0
        self.transport.inject_ws_flap_on_next_goal = 0.0
        # Set session_intent BEFORE bot spawns so the very first cruise turn sees the right intent
        self.plugin.session_intent = intent
        res = await self.controller.load_scenario(
            scenario, connect=connect, runtime_timings=runtime_timings
        )
        self.last_world_state = dict(res.get("state") or {})
        await self.plugin.sync_status()
        if intent:
            self.plugin.session_intent = intent
        if connect:
            await wait_until(lambda: self.plugin.snapshot.connected is True, max_wait=3.0)
        return self.last_world_state

    def set_intent(self, intent: str) -> None:
        """Update live `session_intent` without resetting the world (for multi-day marathons)."""
        self.plugin.session_intent = intent
        if hasattr(self.plugin.brain, "_wake"):
            self.plugin.brain._wake()

    @contextlib.asynccontextmanager
    async def pause_brain(self) -> AsyncIterator[None]:
        """Temporarily suspend autonomous brain loop while running scripted `dispatch_goal`."""
        prev = self.plugin.enable_brain
        self.plugin.enable_brain = False
        async with self.plugin.brain._decision_lock:
            pass
        try:
            yield
        finally:
            self.plugin.enable_brain = prev
            if prev and hasattr(self.plugin.brain, "_wake"):
                self.plugin.brain._wake()

    async def inspect(self) -> dict[str, Any]:
        res = await self.controller.inspect_world()
        self.last_world_state = dict(res.get("state") or {})
        return self.last_world_state

    async def run_until(
        self,
        predicate: Callable[[dict[str, Any], MinecraftPlugin, SimulatedEngineGateway], Any],
        *,
        max_seconds: float = 8.0,
        poll_interval: float = 0.05,
        step_ticks: int = 2,
        advance_clock_s: float = 0.25,
    ) -> dict[str, Any]:
        """Drive real `McPlayBrain` + Node physics until `predicate` becomes truthy or times out."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_seconds
        while True:
            state = await self.inspect()
            if predicate(state, self.plugin, self.gateway):
                return state
            if loop.time() >= deadline:
                raise TimeoutError(
                    "Scenario predicate not met within timeout.\n" + self.format_diagnostics(state)
                )
            if step_ticks > 0:
                await self.controller.step_ticks(step_ticks)
            if advance_clock_s > 0:
                self.clock.advance(advance_clock_s)
            if hasattr(self.plugin.brain, "_wake"):
                self.plugin.brain._wake()
            await asyncio.sleep(poll_interval)

    def assert_zero_violations(
        self,
        state: dict[str, Any] | None = None,
        *,
        allow_codes: tuple[str, ...] = (),
    ) -> None:
        st = state or self.last_world_state
        assert self.egress_guard.blocked_urls == [], (
            f"External network egress attempted: {self.egress_guard.blocked_urls}"
        )
        inv = st.get("invariants") or {}
        violations = [
            v
            for v in (inv.get("violations") or [])
            if v.get("severity") == "error" and v.get("code") not in allow_codes
        ]
        assert not violations, (
            f"Invariant violations detected: {json.dumps(violations, ensure_ascii=False)}\n"
            + self.format_diagnostics(st)
        )

    def format_diagnostics(self, state: dict[str, Any] | None = None) -> str:
        st = state or self.last_world_state
        telemetry = self.plugin.brain.telemetry()
        summary = {
            "plugin_snapshot": self.plugin.status_dict(),
            "brain_action_log": telemetry.get("action_log", [])[-10:],
            "brain_waypoints": telemetry.get("waypoints", []),
            "brain_active_plan": telemetry.get("active_plan", ""),
            "brain_last_reason": telemetry.get("brain_last_reason", ""),
            "gateway_counts": {
                "screen": len(self.gateway.screen_calls),
                "generate": len(self.gateway.generate_calls),
                "blocked": self.gateway.blocked_calls,
                "l1_skips": self.gateway.l1_skips,
            },
            "last_decisions": self.gateway.decisions[-6:],
            "node_world_state": st,
        }
        return json.dumps(summary, ensure_ascii=False, indent=2, default=str)[:4500]


@contextlib.asynccontextmanager
async def open_sim_campaign(
    sim_server: SimServerProcess,
    *,
    settings: Any,
    brain_config: McBrainConfig | None = None,
    policy: SurvivalPolicyPlanner | None = None,
    overlay: ScriptedPolicyOverlay | None = None,
    enable_brain: bool = True,
) -> AsyncIterator[SimCampaignContext]:
    """Spin up full-stack `hakimi-surf` + `PluginBus` + `MinecraftPlugin` <-> Tier-1 Node WS."""
    egress_guard = NoExternalNetworkGuard()
    with egress_guard:
        s = settings.model_copy(
            update={
                "admin_token": SecretStr(TOKEN),
                "owner_qq_id": "20000",
            }
        )
        gw = SimulatedEngineGateway(policy=policy, overlay=overlay)
        app = create_app(s, gateway_factory=lambda *_: gw, start_workers=False)
        controller = SimWorldController(sim_server.control_url)
        transport = SimNodeTransport(sim_server.bridge_ws_url, sim_server.token)
        clock = SimVirtualClock()

        async with app.router.lifespan_context(app):
            svc = app.state.service
            if getattr(svc, "kernel", None) is None:
                svc.kernel = PluginKernel()
            svc.modules.unregister("minecraft")
            await svc.life_engine.initialize()
            bus: PluginBus = (
                getattr(svc, "plugin_bus", None) or svc.modules.systems["plugin_bus"].plugin_bus
            )

            # Ensure shared Node server starts in clean standby (no leaked bot from prior test!)
            await controller.load_scenario({"preset": "plains_forest"}, connect=False)

            transport.on_event = svc._relay_node_event
            transport.on_state = svc._relay_node_state
            svc.node_transport = transport
            await transport.connect()

            token, _ = await bus.create_plugin(
                "minecraft",
                "Minecraft",
                ["actions", "sensors", "node_bridge", "thinking_scenes"],
                node_region="CN",
            )
            pipe = _BiPipe(bus, "minecraft")
            plugin = MinecraftPlugin(
                ws_url=DEFAULT_WS_URL,
                token=token,
                connect_factory=pipe.connect_factory,
                enable_brain=enable_brain,
                clock=clock,
                brain_config=brain_config or fast_brain_config(),
            )
            await plugin.client.start()
            try:
                assert await plugin.client.wait_connected(timeout=3.0)
                await wait_until(
                    lambda: isinstance(svc.modules.get("minecraft"), RemoteModuleProxy),
                    max_wait=3.0,
                )
                await wait_until(lambda: plugin.bridge_ready is True, max_wait=3.0)
                yield SimCampaignContext(
                    app=app,
                    service=svc,
                    bus=bus,
                    plugin=plugin,
                    gateway=gw,
                    transport=transport,
                    controller=controller,
                    clock=clock,
                    egress_guard=egress_guard,
                )
            finally:
                with contextlib.suppress(Exception):
                    await controller.load_scenario({"preset": "plains_forest"}, connect=False)
                await plugin.close()
                await pipe.shutdown()
                await transport.close()
                await controller.close()
