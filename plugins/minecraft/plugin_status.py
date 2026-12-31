"""Status telemetry, sensor formatting, and context serialization for `MinecraftPlugin`."""

from __future__ import annotations

import hashlib
import inspect
from typing import Any

from hakimi_plugin_sdk.mc_common import fmt_num, serialize_pos

from .play_brain_models import _sanitize_text

_fmt_num = fmt_num
_ACTIVITY_HEARTBEAT_SECONDS = 5.0


class _MinecraftPluginStatusMixin:
    """Mixin providing status payloads, sensor summaries, context reads, and bus pushes."""

    def compute_planning_fingerprint(self) -> str:
        """Compute compact plugin-owned state fingerprint for macro planner silence breaking."""
        snap = self.snapshot
        parts: list[str] = [
            f"connected={int(bool(snap.connected))}",
            f"paused={int(bool(self.paused))}",
            f"bridge_ready={int(bool(self.bridge_ready))}",
        ]
        stage = _sanitize_text(self.brain.current_progression_stage(snap), max_tokens=6)[
            :24
        ].strip()
        if stage:
            parts.append(f"stage={stage}")
        parts.append(f"players={int(bool(snap.nearby_players))}")
        ideas = [
            str(item).strip()
            for item in self.brain._progression.pending_build_ideas[:10]
            if str(item or "").strip()
        ]
        if ideas:
            digest = hashlib.sha256("\x1f".join(ideas).encode("utf-8")).hexdigest()[:6]
            parts.append(f"ideas={len(ideas)}:{digest}")
        else:
            parts.append("ideas=0")
        return ",".join(parts)

    def status_dict(self) -> dict[str, Any]:
        """Return a strictly sanitized status dictionary with nested ``brain`` telemetry."""
        snap = self.snapshot
        out: dict[str, Any] = {
            "bridge_ready": bool(self.bridge_ready),
            "mc_enabled": bool(self.mc_enabled),
            "mc_configured": bool(self.mc_configured),
            "connected": bool(snap.connected),
            "paused": bool(self.paused),
            "dimension": _sanitize_text(snap.dimension, max_tokens=12),
            "pos": serialize_pos(snap.pos),
            "health": snap.health,
            "food": snap.food,
            "activity": _sanitize_text(snap.activity, max_tokens=20),
            "active_task": _sanitize_text(snap.active_task, max_tokens=12)[:24],
            "nearby_entities": [
                clean
                for item in snap.nearby_entities[:5]
                if (clean := _sanitize_text(item, max_tokens=20))
            ],
            "nearby_players": [
                clean
                for item in snap.nearby_players[:6]
                if (clean := _sanitize_text(item, max_tokens=10))
            ],
            "recent_chat_or_sign": _sanitize_text(snap.recent_chat_or_sign, max_tokens=20),
            "equipment": dict(snap.equipment),
            "inventory_summary": list(snap.inventory_summary[:16]),
            "free_slots": snap.free_slots,
            "safe_food_count": snap.safe_food_count,
            "in_water": bool(snap.in_water),
            "in_shelter": bool(snap.in_shelter),
            "sky_exposed": snap.sky_exposed,
            "combat_mode": snap.combat_mode,
            "time_of_day": snap.time_of_day,
            "nearby_resources": list(snap.nearby_resources[:12]),
            "reflex_modes": list(snap.reflex_modes[:8]),
            "updated_at": float(snap.updated_at),
            "planning_fingerprint": self.compute_planning_fingerprint(),
            "brain": self.brain.telemetry(),
        }
        if snap.sky_light is not None:
            out["sky_light"] = snap.sky_light
        if snap.guard_target:
            out["guard_target"] = snap.guard_target
        if snap.wearing_gold_armor:
            out["wearing_gold_armor"] = True
        if snap.has_water_bucket:
            out["has_water_bucket"] = True
        if snap.is_sleeping:
            out["is_sleeping"] = True
        if isinstance(snap.nearby_bed_pos, tuple):
            out["nearby_bed_pos"] = [float(v) for v in snap.nearby_bed_pos]
        if snap.shared_homes:
            out["shared_homes"] = True
            out["inside_home"] = snap.inside_home
            if snap.sheltered_bed_pos:
                out["sheltered_bed_pos"] = list(snap.sheltered_bed_pos)
        if snap.ripe_crops is not None:
            out["ripe_crops"] = list(snap.ripe_crops)
        if isinstance(snap.cave_entry_pos, tuple):
            out["cave_entry_pos"] = [float(v) for v in snap.cave_entry_pos]
        if isinstance(snap.last_death_pos, tuple):
            out["last_death_pos"] = [float(v) for v in snap.last_death_pos]
        if snap.last_death_dimension:
            out["last_death_dimension"] = snap.last_death_dimension
        if snap.last_death_at is not None:
            out["last_death_at"] = snap.last_death_at
        return out

    def format_sensor_summary(self) -> str:
        """Format rich macro-visible sensor text for both offline and online Minecraft states."""
        snap = self.snapshot
        if not snap.connected:
            cached_stage = (
                self.brain._progression.progression_stage or self.brain._progression.highest_stage
            )
            camp_keys = list(self.brain.camp_landmarks_summary(limit=3).keys())
            last_brief = self.brain._progression.last_session_summary
            pending_ideas = self.brain._progression.pending_build_ideas
            extra: list[str] = []
            delay = self.brain.watch.delay(self.clock())
            if delay:
                extra.append(f"连续无进展，{(delay + 59) // 60} 分钟后再自动上线")
            if cached_stage:
                extra.append(f"阶段:{cached_stage}")
            if camp_keys:
                extra.append(f"营地:{','.join(camp_keys)}")
            if last_brief:
                extra.append(f"上次:{last_brief[:36]}")
            if pending_ideas:
                extra.append(f"待建:{pending_ideas[-1][:24]}")
            if self.bridge_ready:
                if not extra:
                    if not snap.activity or snap.activity == "待机":
                        return "MC躯干就绪(待机)"
                    return f"MC待机 {snap.activity}".strip()
                base = (
                    "MC待机"
                    if (not snap.activity or snap.activity == "待机")
                    else f"MC待机 {snap.activity}".strip()
                )
                return _sanitize_text(" ".join([base, *extra]), max_tokens=90)
            if extra:
                base = (
                    "MC离线"
                    if (not snap.activity or snap.activity == "离线")
                    else f"MC离线 {snap.activity}".strip()
                )
                return _sanitize_text(" ".join([base, *extra]), max_tokens=90)
            if snap.activity:
                return "MC离线" if snap.activity == "离线" else f"MC离线 {snap.activity}".strip()
            return "MC离线" if self._has_snapshot else ""

        parts = ["MC在线"]
        stage = self.brain.current_progression_stage(snap)
        if stage:
            parts.append(f"阶段:{stage}")
        if snap.dimension:
            parts.append(f"维度:{snap.dimension}")
        if snap.pos is not None:
            if isinstance(snap.pos, tuple):
                x, y, z = snap.pos
                parts.append(f"坐标:({_fmt_num(x)}, {_fmt_num(y)}, {_fmt_num(z)})")
            else:
                parts.append(f"坐标:{snap.pos}")
        if snap.health is not None:
            parts.append(f"生命:{_fmt_num(snap.health)}/20")
        if snap.activity:
            parts.append(f"正在:{snap.activity}")
        if snap.food is not None:
            parts.append(f"饱食:{_fmt_num(snap.food)}/20")
        if snap.nearby_players:
            parts.append(f"玩家:{','.join(snap.nearby_players[:3])}")
        # sensor.read is shared by every chat and the macro planner. Player chat
        # and signs use the same field, and L2 next_goal can quote either one.
        # Only an autonomous connect carries a host-approved public intent.
        if self.planner_session and self.session_intent:
            clean_intent = _sanitize_text(self.session_intent, max_tokens=16)[:24]
            if clean_intent:
                parts.append(f"意图:{clean_intent}")
        if snap.nearby_entities:
            parts.append(f"附近:{','.join(snap.nearby_entities)}")
        if snap.combat_mode == "guard":
            parts.append(f"模式:护卫({snap.guard_target})" if snap.guard_target else "模式:护卫")
        if snap.time_of_day:
            parts.append(f"时段:{snap.time_of_day}")
        return _sanitize_text(" ".join(parts), max_tokens=90)

    async def _sensor_summary(self, _params: dict[str, Any] | None = None) -> str:
        return self.format_sensor_summary()

    def build_context_data(self, *, limit: int = 4, owner_private: bool = False) -> dict[str, Any]:
        """Return compact, privacy-safe MC state for planner and chat context (online/offline)."""
        if not self.enabled:
            return {}
        try:
            lim = max(1, min(5, int(limit)))
        except (TypeError, ValueError):
            lim = 4
        snap = self.snapshot
        ctx: dict[str, Any] = {
            "connected": bool(snap.connected),
            "progression_stage": self.brain.current_progression_stage(snap),
            "gear_summary": self.brain._progression.gear_summary,
            "last_session_summary": self.brain._progression.last_session_summary,
            "pending_build_ideas": list(self.brain._progression.pending_build_ideas[-lim:]),
            "camp_waypoints": self.brain.camp_landmarks_summary(limit=min(lim, 4)),
            "nearby_players": list(snap.nearby_players[:6]) if snap.connected else [],
        }
        if self.brain._progression.highest_stage:
            ctx["highest_stage"] = self.brain._progression.highest_stage
        if not snap.connected and (delay := self.brain.watch.delay(self.clock())):
            ctx["auto_connect_retry_seconds"] = delay
        if snap.connected:
            if snap.dimension:
                ctx["dimension"] = _sanitize_text(snap.dimension, max_tokens=12)
            if snap.activity:
                ctx["activity"] = _sanitize_text(snap.activity, max_tokens=16)[:32]
            if (owner_private or self.planner_session) and self.session_intent:
                ctx["session_intent"] = _sanitize_text(self.session_intent, max_tokens=20)[:40]
            if owner_private and self.brain._active_plan:
                ctx["active_plan"] = _sanitize_text(self.brain._active_plan, max_tokens=20)[:40]
        return ctx

    async def _rpc_context_read(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        request = params if isinstance(params, dict) else {}
        return self.build_context_data(
            limit=request.get("limit", 4), owner_private=request.get("audience") == "owner_private"
        )

    def compute_unavailable_actions(self) -> dict[str, str | None]:
        """Compute macro-visible session availability for `PluginBus` `unavailable_actions`."""
        if not self.node_online:
            connect_reason: str | None = "node_disconnected"
        elif not self.bridge_ready:
            connect_reason = "mc_bridge_disconnected"
        elif self.paused:
            connect_reason = "mc_paused"
        elif self.snapshot.connected:
            connect_reason = "mc_already_connected"
        else:
            connect_reason = None

        if not self.snapshot.connected:
            disconnect_reason: str | None = "mc_server_not_connected"
        elif not self.node_online:
            disconnect_reason = "node_disconnected"
        else:
            disconnect_reason = None

        if not self.enabled:
            build_plan_reason: str | None = "module_disabled"
        elif self._has_bridge_config_flags and not self.mc_enabled:
            build_plan_reason = "mc_disabled"
        elif self._has_bridge_config_flags and not self.mc_configured:
            build_plan_reason = "mc_unconfigured"
        else:
            build_plan_reason = None

        return {
            "mc.connect": connect_reason,
            "mc.disconnect": disconnect_reason,
            "mc.build_plan": build_plan_reason,
        }

    async def _push_client_status(self) -> None:
        if not self.client.connected:
            return
        status = self.status_dict()
        push_fn = self.client.push_status
        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(push_fn)
        except (TypeError, ValueError):
            sig = None
        if sig is not None and (
            "unavailable_actions" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        ):
            kwargs["unavailable_actions"] = self.compute_unavailable_actions()
        await push_fn(status, **kwargs)

    async def _push_status_and_activity(self) -> None:
        if not self.client.connected:
            return
        await self._push_client_status()
        snap = self.snapshot
        if snap.connected and not self.paused and self.bridge_ready:
            task = snap.active_task or "online"
            disconnected = False
        else:
            task = ""
            disconnected = not snap.connected
        # The world activity lease lasts 40 s. Each renewal writes to the
        # store on the same FIFO as milestones. Only status needs every change
        # in vitals or position. Publish task/connection transitions at once.
        last = self._last_activity_report
        now = self.clock()
        if (
            last
            and last[:2] == (task, disconnected)
            and 0 <= now - last[2] < _ACTIVITY_HEARTBEAT_SECONDS
        ):
            return
        await self.client.report_activity(
            task, updated_at=snap.updated_at, disconnected=disconnected
        )
        self._last_activity_report = (task, disconnected, now)
