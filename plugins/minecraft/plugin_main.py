"""Standalone hot-plug Minecraft bridge plugin (CN node, HIGH attention)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import time
from typing import Any, Literal

import httpx

from hakimi_plugin_sdk import (
    HakimiPluginClient,
    PluginRuntimeConfig,
    ThinkingSceneSpec,
    parse_bool_env,
    resolve_plugin_connection_env,
    run_plugin_main,
)
from hakimi_plugin_sdk.mc_common import (
    BRIDGE_FLAG_KEYS as _BRIDGE_FLAG_KEYS,
)
from hakimi_plugin_sdk.mc_common import (
    NON_SNAPSHOT_KEYS as _NON_SNAPSHOT_KEYS,
)
from hakimi_plugin_sdk.mc_common import (
    SNAPSHOT_FIELD_KEYS as _SNAPSHOT_FIELD_KEYS,
)
from hakimi_plugin_sdk.mc_common import (
    MinecraftSnapshot,
    downgrade_tactical_importance,
    enrich_mc_milestone_payload,
    is_mc_build_inspiration_text,
    sanitize_snapshot_dict,
)

from .play_brain import McBrainConfig, McPlayBrain, _parse_nearby_entity, _sanitize_text
from .plugin_dispatch import _ACTION_SPECS, _MinecraftPluginDispatchMixin
from .plugin_status import _MinecraftPluginStatusMixin
from .plugin_transport import (
    _BRAIN_MILESTONE_EVENTS,
    _DISPATCH_GOAL_RPC_TIMEOUT,
    _MinecraftPluginTransportMixin,
)

log = logging.getLogger("hakimi_plugin_minecraft")

_HEALTH_ALERT_COOLDOWN_SECONDS = 60.0
_LOW_FOOD_EMIT_COOLDOWN_SECONDS = 300.0
_CONNECT_FAILED_IDLE_ACTIVITIES = frozenset({"待机", "已暂停", "连接已断开", "离线"})


class MinecraftPlugin(
    _MinecraftPluginStatusMixin,
    _MinecraftPluginTransportMixin,
    _MinecraftPluginDispatchMixin,
):
    """Out-of-process Minecraft capability plugin wrapping HakimiPluginClient."""

    def __init__(
        self,
        *,
        ws_url: str,
        token: str,
        mc_bridge_url: str = "",
        mc_bridge_token: str = "",
        bridge_transport: Any = None,
        http: httpx.AsyncClient | None = None,
        clock: Any = None,
        connect_factory: Any = None,
        reconnect_min: float = 1.0,
        reconnect_max: float = 30.0,
        enable_brain: bool = False,
        brain_config: McBrainConfig | None = None,
    ) -> None:
        self.mc_bridge_url = mc_bridge_url.strip()
        self._mc_bridge_token = mc_bridge_token.strip()
        self.bridge_transport = bridge_transport
        self._owns_http = http is None
        self.http = http if http is not None else httpx.AsyncClient(follow_redirects=False)
        self.clock = clock if clock is not None else time.time

        self.enabled: bool = True
        self.node_online: bool = bool(self.mc_bridge_url or self.bridge_transport is not None)
        self.snapshot = MinecraftSnapshot()
        self._has_snapshot = False
        self.bridge_ready: bool = False
        self.mc_enabled: bool = False
        self.mc_configured: bool = False
        self._has_bridge_config_flags: bool = False
        self.paused: bool = False
        self.enable_brain: bool = bool(enable_brain)
        self.session_intent: str = ""
        self.planner_session = False
        self._sync_lock = asyncio.Lock()
        self._snapshot_seq: int = 0
        self._last_snapshot_report: tuple[Any, ...] | None = None
        self._last_snapshot_report_at = -1e9
        self._last_activity_report: tuple[str, bool, float] | None = None
        self._evaded_blaze_at: float | None = None
        self._shelter_origin: tuple[float, tuple[float, float, float]] | None = None
        self._shelter_landing: tuple[float, float, float] | None = None
        self._confirmed_dawn_exit = False
        self._last_health_alert_at: float = -1e9
        self._last_low_food_emit_at: float = -1e9
        self._node_disconnect_grace_task: asyncio.Task[None] | None = None
        self._in_node_disconnect_grace: bool = False
        self._grace_prev_connected: bool = False
        self._pending_disconnect_drop: bool = False
        self._connect_pending: bool = False
        self.brain = McPlayBrain(self, config=brain_config)
        if (
            self.bridge_transport is not None
            and getattr(self.bridge_transport, "on_event", None) is None
            and hasattr(self.bridge_transport, "on_event")
        ):
            self.bridge_transport.on_event = self._on_node_event

        if self.enable_brain:
            scopes: tuple[str, ...] = ("actions", "sensors", "node_bridge", "thinking_scenes")
            thinking_scenes: tuple[ThinkingSceneSpec, ...] = (
                ThinkingSceneSpec(
                    key="mc.play",
                    label="MC 实时游玩",
                    default="low",
                    levels=("low", "medium", "high"),
                    output_tokens=2048,
                ),
            )
        else:
            scopes = ("actions", "sensors", "node_bridge")
            thinking_scenes = ()

        config = PluginRuntimeConfig(
            ws_url=ws_url,
            plugin_id="minecraft",
            token=token,
            display_name="Minecraft",
            description="游戏连接、活动目标与建造计划",
            scopes=scopes,
            capabilities=("context_data", "scoped_context"),
            node_region="CN",
            admin_panel="minecraft",
            attention_level="HIGH",
            event_subscriptions=("bili_video_watched", "bili_mc_inspiration"),
            session_exit_action="mc.disconnect",
            reconnect_min=reconnect_min,
            reconnect_max=reconnect_max,
        )
        action_specs = tuple(
            self._build_action_spec(verb, desc, schema)
            for verb, (desc, schema, _) in _ACTION_SPECS.items()
        )
        self.client = HakimiPluginClient(
            config,
            actions=action_specs,
            thinking_scenes=thinking_scenes,
            initial_status=self.status_dict(),
            connect_factory=connect_factory,
        )
        self._bind_handlers()

    def _bind_handlers(self) -> None:
        self.client.on_connect(self._on_connect)
        self.client.sensor(self._sensor_summary)
        self.client.rpc("mc.goal")(self._rpc_goal)
        self.client.rpc("context.read")(self._rpc_context_read)
        self.client.on_node_event(self._on_node_event)
        self.client.on_node_state(self._on_node_state)
        self.client.on_switch(self._on_switch)
        self.client.on_world_event(self._on_world_event)

    def _cancel_node_disconnect_grace(self) -> None:
        task = self._node_disconnect_grace_task
        self._node_disconnect_grace_task = None
        if task is not None and not task.done():
            task.cancel()

    async def close(self) -> None:
        self._cancel_node_disconnect_grace()
        self._in_node_disconnect_grace = False
        self._grace_prev_connected = False
        self._pending_disconnect_drop = False
        self._connect_pending = False
        await self.brain.stop()
        await self.client.stop()
        if self._owns_http:
            await self.http.aclose()

    def _update_bridge_flags(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        nested = raw.get("snapshot")
        if isinstance(nested, dict):
            for key in _BRIDGE_FLAG_KEYS:
                if key in nested:
                    setattr(self, key, bool(nested[key]))
                    if key in ("mc_enabled", "mc_configured"):
                        self._has_bridge_config_flags = True
        for key in _BRIDGE_FLAG_KEYS:
            if key in raw:
                setattr(self, key, bool(raw[key]))
                if key in ("mc_enabled", "mc_configured"):
                    self._has_bridge_config_flags = True

    def _sanitize_snapshot(self, raw: dict[str, Any] | MinecraftSnapshot) -> MinecraftSnapshot:
        return sanitize_snapshot_dict(raw, now=float(self.clock()))

    def _observe_shelter_exit(self, snap: MinecraftSnapshot, *, observed_pos: bool) -> None:
        # The client can independently unseal at dawn while a brain decision
        # is pending. An open roof alone is insufficient evidence of ascent.
        if (
            not snap.connected
            or snap.dimension != "overworld"
            or not snap.pos
            or (snap.health or 0) <= 0
            or self.paused
            or "manual_hold" in snap.reflex_modes
        ):
            self._shelter_origin = None
        elif snap.in_shelter and observed_pos and not snap.active_task:
            self._shelter_origin = (self.clock(), snap.pos)
        elif self._shelter_origin:
            start, pos = self._shelter_origin
            if not 0 <= self.clock() - start <= 30 or math.dist(pos, snap.pos) > 6:
                self._shelter_origin = None
            elif (
                not snap.in_shelter
                and snap.time_of_day in ("sunrise", "day")
                and not snap.active_task
                and not snap.in_water
                and snap.sky_exposed is True
                and snap.pos[1] >= pos[1] + 0.95
                and any(math.floor(snap.pos[i]) != math.floor(pos[i]) for i in (0, 2))
            ):
                # Partial receipts can inherit the last position. Only new
                # coordinates can corroborate a landing.
                if observed_pos:
                    self._confirmed_dawn_exit = bool(
                        self._shelter_landing and math.dist(self._shelter_landing, snap.pos) < 0.1
                    )
                    self._shelter_landing = snap.pos
                return
        self._shelter_landing = None
        self._confirmed_dawn_exit = False

    def just_left_shelter(self) -> bool:
        return bool(
            self._confirmed_dawn_exit
            and self._shelter_origin
            and not self.paused
            and 0 <= self.clock() - self._shelter_origin[0] <= 30
        )

    def _store_snapshot(
        self,
        sanitized: MinecraftSnapshot,
        *,
        observe_brain: bool = True,
        partial: bool = False,
        observed_pos: bool = True,
        observed_inventory: bool = True,
    ) -> MinecraftSnapshot:
        self._observe_shelter_exit(sanitized, observed_pos=observed_pos)
        self.snapshot = sanitized
        if (
            not sanitized.connected
            or sanitized.dimension != "the_nether"
            or sanitized.combat_mode != "evade"
            or sanitized.nearby_players
            or self.paused
            or "manual_hold" in sanitized.reflex_modes
            or (sanitized.health or 0) < 16
        ):
            self._evaded_blaze_at = None
        elif "evade_active" in sanitized.reflex_modes and any(
            ent.name == "blaze" and not ent.blocked and ent.dist_m is not None
            for ent in map(_parse_nearby_entity, sanitized.nearby_entities)
        ):
            self._evaded_blaze_at = self.clock()
        if not partial or sanitized.connected:
            self._has_snapshot = True
        self._snapshot_seq += 1
        if observe_brain:
            if sanitized.connected and self.enable_brain:
                solo = self.brain._local_survival_enabled(sanitized)
                if self.brain.watch.observe(
                    sanitized,
                    self.clock(),
                    excluded=(
                        not self.enabled
                        or self.paused
                        or self.brain._has_manual_objective()
                        or self.brain._is_sheltered(sanitized)
                        or (sanitized.inside_home and self.brain._is_night_time(sanitized))
                        or sanitized.is_sleeping
                        or bool(sanitized.nearby_players)
                        or "manual_hold" in sanitized.reflex_modes
                        or sanitized.combat_mode == "guard"
                    ),
                    complete=solo and observed_pos and observed_inventory and not partial,
                ):
                    self.brain._schedule_progression_save()
            self.brain.observe_snapshot(sanitized)
        return sanitized

    def apply_snapshot(
        self,
        raw: dict[str, Any] | MinecraftSnapshot,
        *,
        observe_brain: bool = True,
    ) -> MinecraftSnapshot:
        """Sanitize and store a remote Mineflayer snapshot synchronously."""
        self._update_bridge_flags(raw)
        return self._store_snapshot(self._sanitize_snapshot(raw), observe_brain=observe_brain)

    def ingest_rpc_snapshot(self, data: dict[str, Any] | None) -> MinecraftSnapshot:
        """Synchronously apply bridge flags and snapshot returned in an RPC receipt."""
        if not isinstance(data, dict):
            return self.snapshot
        prev_connected = self.snapshot.connected
        was_initialized = self._has_snapshot
        had_grace = self._grace_prev_connected
        self._update_bridge_flags(data)
        raw_snap = data.get("snapshot")
        curr: MinecraftSnapshot | None = None
        if isinstance(raw_snap, dict):
            if "connected" in raw_snap:
                merged_snap = dict(raw_snap)
            else:
                merged_snap = {**self.snapshot.model_dump(), **raw_snap}
            for flag in _BRIDGE_FLAG_KEYS:
                if flag in data and flag not in merged_snap:
                    merged_snap[flag] = data[flag]
            curr = self._store_snapshot(
                self._sanitize_snapshot(merged_snap),
                observed_pos="pos" in raw_snap,
                observed_inventory="inventory_counts" in raw_snap,
            )
        else:
            stripped = {k: v for k, v in data.items() if k not in _NON_SNAPSHOT_KEYS}
            snapshot_fields = {k: v for k, v in stripped.items() if k in _SNAPSHOT_FIELD_KEYS}
            if snapshot_fields:
                merged = {**self.snapshot.model_dump(), **snapshot_fields}
                curr = self._store_snapshot(
                    self._sanitize_snapshot(merged),
                    observed_pos="pos" in snapshot_fields,
                    observed_inventory="inventory_counts" in snapshot_fields,
                )
        if curr is None:
            return self.snapshot
        if curr.connected:
            self._pending_disconnect_drop = False
            self._connect_pending = False
            self.brain.note_players(curr.nearby_players)
        elif (was_initialized or had_grace) and (prev_connected or had_grace):
            # Latch mid-action disconnect so recap/mc_disconnected are never swallowed.
            self._pending_disconnect_drop = True
        return curr

    async def flush_pending_disconnect(self, *, reason: str = "disconnected") -> bool:
        """Finalize a mid-action disconnect latched by ``ingest_rpc_snapshot``."""
        if not self._pending_disconnect_drop or self.snapshot.connected:
            self._pending_disconnect_drop = False
            return False
        self._pending_disconnect_drop = False
        self._in_node_disconnect_grace = False
        self._grace_prev_connected = False
        self._connect_pending = False
        self._cancel_node_disconnect_grace()
        await self._execute_disconnect_teardown(reason=reason)
        self._last_activity_report = None
        if self.client.connected:
            await self.client.report_activity("", disconnected=True)
        return True

    def apply_status(self, raw: dict[str, Any]) -> MinecraftSnapshot:
        """Apply bridge status flags and any full or partial snapshot."""
        if not isinstance(raw, dict):
            return self.snapshot
        self._update_bridge_flags(raw)
        nested = raw.get("snapshot")
        if isinstance(nested, dict):
            return self._store_snapshot(self._sanitize_snapshot(nested))
        stripped = {k: v for k, v in raw.items() if k not in _NON_SNAPSHOT_KEYS}
        snapshot_fields = {k: v for k, v in stripped.items() if k in _SNAPSHOT_FIELD_KEYS}
        if snapshot_fields:
            merged = {**self.snapshot.model_dump(), **snapshot_fields}
            self._store_snapshot(
                self._sanitize_snapshot(merged), partial=True, observed_pos="pos" in snapshot_fields
            )
        return self.snapshot

    def _macro_importance(
        self,
        event_type: str,
        raw_importance: Literal["low", "normal", "high"],
    ) -> Literal["low", "normal", "high"]:
        """Downgrade high-importance tactical reflexes so they never wake LifeBlockPlanner."""
        return downgrade_tactical_importance(event_type, raw_importance)

    def _enrich_rare_find_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Attach a safe, public-ready Chinese `patrol_summary` to `mc_rare_find` payloads."""
        return enrich_mc_milestone_payload(
            "mc_rare_find",
            payload,
            default_dimension=self.snapshot.dimension,
        )

    async def _emit_world_event_safe(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        importance: Literal["low", "normal", "high"] = "normal",
        business_key: str | None = None,
        **extra: Any,
    ) -> None:
        if not self.client.connected:
            return
        out_payload = enrich_mc_milestone_payload(
            event_type,
            dict(payload) if payload is not None else {},
            default_dimension=self.snapshot.dimension,
        )
        emit_fn = self.client.emit_world_event
        kwargs: dict[str, Any] = {
            "importance": importance,
            "business_key": business_key,
        }
        if extra:
            try:
                sig = inspect.signature(emit_fn)
            except (TypeError, ValueError):
                sig = None
            if sig is None or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                kwargs.update(extra)
            else:
                for k, v in extra.items():
                    if k in sig.parameters:
                        kwargs[k] = v
        await emit_fn(event_type, out_payload, **kwargs)

    def _should_forward_low_food(self, event_data: dict[str, Any]) -> bool:
        """Gate `mc_low_food` emissions so well-fed snapshots or 180s noise never flood DB/brain."""
        raw_food = event_data.get("food")
        if not isinstance(raw_food, (int, float)) or isinstance(raw_food, bool):
            raw_food = self.snapshot.food
        food: float | None = None
        if (
            isinstance(raw_food, (int, float))
            and not isinstance(raw_food, bool)
            and math.isfinite(float(raw_food))
        ):
            food = float(raw_food)
        if food is not None and food >= 16.0:
            return False
        now = float(self.clock())
        if now - self._last_low_food_emit_at < _LOW_FOOD_EMIT_COOLDOWN_SECONDS:
            return False
        self._last_low_food_emit_at = now
        return True

    async def _emit_milestone(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        importance: Literal["low", "normal", "high"] = "normal",
        business_key: str | None = None,
    ) -> None:
        if not self.client.connected:
            return
        macro_imp = self._macro_importance(event_type, importance)
        await self._emit_world_event_safe(
            event_type,
            payload if payload is not None else {},
            importance=macro_imp,
            business_key=business_key,
        )

    def _clear_stale_connect_intent_if_idle(self, activity: str) -> None:
        """Clear stale connect state & `session_intent` when connect falls back to idle."""
        if (
            not self.snapshot.connected
            and not self._in_node_disconnect_grace
            and (self.session_intent or self._connect_pending)
            and str(activity or "").strip() in _CONNECT_FAILED_IDLE_ACTIVITIES
        ):
            self.session_intent = ""
            self.planner_session = False
            self._connect_pending = False
            if (
                self.brain._session_started_at is not None
                and not self.brain._session_chat_highlights
                and not self.brain._session_milestones
            ):
                self.brain._session_started_at = None
                self.brain._recap.session_started_wall_ts = None

    async def _handle_idle_disconnected_milestone(self, event_data: dict[str, Any]) -> None:
        """Preserve exact idle-disconnect recap reason when L0 auto-disconnects."""
        idle_reason = (
            _sanitize_text(str(event_data.get("reason") or ""), max_tokens=16)[:32]
            or "idle_disconnected"
        )
        await self.brain.flush_session_recap(reason=idle_reason)

    async def update_snapshot(
        self,
        raw: dict[str, Any] | MinecraftSnapshot,
        *,
        milestone: dict[str, Any] | None = None,
        clear_connect_intent: bool = True,
    ) -> MinecraftSnapshot:
        """Sanitize snapshot, update local state, and emit transition milestones."""
        prev = self.snapshot
        was_initialized = self._has_snapshot
        had_grace = self._grace_prev_connected
        had_pending_drop = self._pending_disconnect_drop
        self._pending_disconnect_drop = False
        effective_prev_connected = prev.connected or had_grace or had_pending_drop
        curr = self.apply_snapshot(raw)
        resumed_from_grace = False
        if curr.connected:
            resumed_from_grace = had_grace
            self._in_node_disconnect_grace = False
            self._grace_prev_connected = False
            self._connect_pending = False
            self._cancel_node_disconnect_grace()
            self.brain.note_session_connected()
            self.brain.note_players(curr.nearby_players)
        elif effective_prev_connected:
            self._in_node_disconnect_grace = False
            self._grace_prev_connected = False
            self._connect_pending = False
            self._cancel_node_disconnect_grace()
            self.session_intent = ""
            self.planner_session = False
        elif clear_connect_intent:
            self._clear_stale_connect_intent_if_idle(curr.activity)

        explicit = milestone or (raw.get("milestone") if isinstance(raw, dict) else None)
        is_disconnect_drop = (
            (was_initialized or had_grace or had_pending_drop)
            and effective_prev_connected
            and not curr.connected
        )
        prepared_recap: dict[str, Any] | None = None
        prepared_recap_reason = "disconnected"
        if is_disconnect_drop:
            if (
                isinstance(explicit, dict)
                and _sanitize_text(str(explicit.get("event_type") or ""), max_tokens=16)
                == "mc_idle_disconnected"
            ):
                ep = explicit.get("payload") if isinstance(explicit.get("payload"), dict) else {}
                prepared_recap_reason = (
                    _sanitize_text(str(ep.get("reason") or ""), max_tokens=16)[:32]
                    or "idle_disconnected"
                )
            prepared_recap = self.brain.prepare_session_recap(reason=prepared_recap_reason)
            self.brain.on_disconnect()
        exp_type = ""
        if isinstance(explicit, dict) and explicit.get("event_type"):
            imp_raw = explicit.get("importance", "normal")
            imp: Literal["low", "normal", "high"] = (
                imp_raw if imp_raw in ("low", "normal", "high") else "normal"
            )
            exp_type = _sanitize_text(str(explicit["event_type"]), max_tokens=16) or str(
                explicit["event_type"]
            )
            exp_payload = dict(explicit.get("payload") or {})
            if exp_type == "mc_low_food" and not self._should_forward_low_food(exp_payload):
                exp_type = ""
            else:
                if exp_type in {"mc_health_alert", "mc_death"}:
                    self._last_health_alert_at = float(self.clock())
                await self._emit_milestone(
                    exp_type,
                    exp_payload,
                    importance=imp,
                    business_key=explicit.get("event_id"),
                )
                if exp_type == "mc_idle_disconnected":
                    await self.brain.emit_prepared_session_recap(
                        prepared_recap, reason=prepared_recap_reason
                    )
                    prepared_recap = None
                    await self._handle_idle_disconnected_milestone(exp_payload)
                elif exp_type in _BRAIN_MILESTONE_EVENTS:
                    self.brain.on_milestone(exp_type, exp_payload)

        if (
            not effective_prev_connected
            and curr.connected
            and not resumed_from_grace
            and exp_type != "mc_connected"
        ):
            await self._emit_milestone(
                "mc_connected",
                {"dimension": curr.dimension, "activity": curr.activity},
                importance="normal",
            )
        elif is_disconnect_drop and exp_type not in ("mc_disconnected", "mc_idle_disconnected"):
            await self._emit_milestone(
                "mc_disconnected",
                {"activity": curr.activity},
                importance="normal",
            )
        elif (
            prev.connected
            and curr.connected
            and prev.dimension
            and curr.dimension
            and prev.dimension != curr.dimension
            and exp_type != "dimension_changed"
        ):
            await self._emit_milestone(
                "dimension_changed",
                {"from": prev.dimension, "to": curr.dimension},
                importance="normal",
            )

        if (
            curr.connected
            and curr.health is not None
            and prev.health is not None
            and (prev.health > 4 and 0 < curr.health <= 4)
        ):
            now = float(self.clock())
            if now - self._last_health_alert_at >= _HEALTH_ALERT_COOLDOWN_SECONDS:
                self._last_health_alert_at = now
                alert_payload = {"health": curr.health, "dimension": curr.dimension}
                await self._emit_milestone(
                    "mc_health_alert",
                    alert_payload,
                    importance="normal",
                )
                self.brain.on_milestone("mc_health_alert", alert_payload)
        if prepared_recap is not None:
            await self.brain.emit_prepared_session_recap(
                prepared_recap, reason=prepared_recap_reason
            )
        if not is_disconnect_drop:
            self.brain.on_snapshot(curr, already_observed=True)
        await self.brain.flush_progression_milestones()
        return curr

    async def _on_world_event(self, event: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(event, dict):
            return
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if payload.get("private_first"):
            return
        source_module = str(event.get("source_module") or "")
        event_type = str(event.get("event_type") or "")
        if payload.get("activity_kind") != "video_learning" and (
            source_module != "bilibili_surf"
            or event_type not in {"bili_video_watched", "bili_mc_inspiration"}
        ):
            return
        topic = str(payload.get("title", ""))
        summary = str(payload.get("summary", ""))
        if event_type == "bili_mc_inspiration" or is_mc_build_inspiration_text(
            f"{topic} {summary}"
        ):
            await self.client.enqueue_reaction(
                "mc.build_plan",
                "刚刷到对胃口的 MC 视频，顺手记下想搭的建造灵感",
                ttl=7200,
                arguments={"topic": topic[:80]},
                legacy_module="minecraft",
                legacy_verb="build_plan",
                source_event_id=str(event.get("id") or ""),
            )


def build_minecraft_plugin_from_env(**overrides: Any) -> MinecraftPlugin:
    """Create a MinecraftPlugin instance from environment variables."""
    ws_url, token = resolve_plugin_connection_env(
        "HAKIMI_PLUGIN_MINECRAFT_TOKEN", overrides=overrides
    )
    kwargs: dict[str, Any] = {
        "ws_url": ws_url,
        "token": token,
        "mc_bridge_url": os.getenv("MC_BRIDGE_URL") or "",
        "mc_bridge_token": os.getenv("MC_BRIDGE_TOKEN") or "",
        "enable_brain": parse_bool_env("MC_BRAIN_ENABLED", default=True),
    }
    kwargs.update(overrides)
    return MinecraftPlugin(**kwargs)


async def main() -> None:
    """Async CLI entrypoint for the Minecraft remote plugin container."""
    await run_plugin_main(build_minecraft_plugin_from_env)


__all__ = [
    "MinecraftPlugin",
    "MinecraftSnapshot",
    "_ACTION_SPECS",
    "_BRAIN_MILESTONE_EVENTS",
    "_DISPATCH_GOAL_RPC_TIMEOUT",
    "build_minecraft_plugin_from_env",
    "main",
]


if __name__ == "__main__":
    asyncio.run(main())
