"""Bridge transport, status synchronization, and node lifecycle for `MinecraftPlugin`."""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any, Literal

import httpx

from hakimi_plugin_sdk import PluginRpcError
from hakimi_plugin_sdk.mc_common import BRIDGE_FLAG_KEYS as _BRIDGE_FLAG_KEYS

from .play_brain_models import _sanitize_text
from .play_brain_receipts import normalize_goal_receipt

log = logging.getLogger("hakimi_plugin_minecraft")

_DISPATCH_GOAL_RPC_TIMEOUT = 46.0

_BRAIN_MILESTONE_EVENTS = frozenset(
    {
        "mc_player_chat",
        "mc_health_alert",
        "mc_death",
        "mc_rare_find",
        "mc_player_spotted",
        "mc_low_food",
        "mc_creeper_alert",
        "mc_combat_retreat",
    }
)


class _MinecraftPluginTransportMixin:
    """Mixin providing bridge RPC transport, status sync, and node disconnect grace handling."""

    async def _apply_status_data(
        self,
        data: dict[str, Any],
        *,
        allow_snapshot: bool = True,
        clear_connect_intent: bool = True,
    ) -> None:
        if allow_snapshot:
            has_nested = isinstance(data.get("snapshot"), dict)
            if has_nested:
                snap = dict(data["snapshot"])
                for flag in _BRIDGE_FLAG_KEYS:
                    if flag in data:
                        snap[flag] = data[flag]
                await self.update_snapshot(snap, clear_connect_intent=clear_connect_intent)
            else:
                prev_connected = self.snapshot.connected
                had_grace = self._grace_prev_connected
                had_pending_drop = self._pending_disconnect_drop
                self._pending_disconnect_drop = False
                effective_prev_connected = prev_connected or had_grace or had_pending_drop
                self.apply_status(data)
                if self.snapshot.connected:
                    self._in_node_disconnect_grace = False
                    self._grace_prev_connected = False
                    self._connect_pending = False
                    self._cancel_node_disconnect_grace()
                    self.brain.note_session_connected()
                    self.brain.note_players(self.snapshot.nearby_players)
                    await self.brain.flush_progression_milestones()
                elif effective_prev_connected and not self.snapshot.connected:
                    self._in_node_disconnect_grace = False
                    self._grace_prev_connected = False
                    self._connect_pending = False
                    self._cancel_node_disconnect_grace()
                    await self._execute_disconnect_teardown(reason="disconnected")
                    self.brain.on_snapshot(self.snapshot, already_observed=True)
                elif clear_connect_intent and "activity" in data:
                    self._clear_stale_connect_intent_if_idle(self.snapshot.activity)
        else:
            self._update_bridge_flags(data)
        self.brain.on_state_change()
        await self._push_status_and_activity()

    async def _call_bridge(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        before = self.snapshot.pos
        data = await self._call_bridge_raw(action, params)
        if action == "mc.dispatch_goal":
            return normalize_goal_receipt(params, data, before)
        return data

    async def _call_bridge_raw(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        rpc_timeout = _DISPATCH_GOAL_RPC_TIMEOUT if action == "mc.dispatch_goal" else 15.0
        if self.bridge_transport is not None:
            call_fn = self.bridge_transport.call
            call_kwargs: dict[str, Any] = {}
            try:
                sig = inspect.signature(call_fn)
            except (TypeError, ValueError):
                sig = None
            if sig is not None and (
                "timeout" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            ):
                call_kwargs["timeout"] = rpc_timeout
            data = await call_fn(action, params, **call_kwargs)
            if not isinstance(data, dict):
                raise PluginRpcError("mc_bridge_invalid_response", "invalid bridge shape")
            self.node_online = True
            return data

        if self.mc_bridge_url:
            endpoint = self.mc_bridge_url.rstrip("/")
            if not endpoint.endswith("/rpc"):
                endpoint = f"{endpoint}/rpc"
            post_kwargs: dict[str, Any] = {
                "json": {"action": action, "params": params},
                "timeout": rpc_timeout,
                "follow_redirects": False,
            }
            if self._mc_bridge_token:
                post_kwargs["headers"] = {"Authorization": f"Bearer {self._mc_bridge_token}"}
            try:
                resp = await self.http.post(endpoint, **post_kwargs)
                resp.raise_for_status()
                data = resp.json()
            except httpx.TimeoutException as exc:
                raise PluginRpcError("mc_bridge_timeout", "mc bridge timed out") from exc
            except httpx.HTTPError as exc:
                raise PluginRpcError("mc_bridge_disconnected", "mc bridge unavailable") from exc
            except ValueError as exc:
                raise PluginRpcError("mc_bridge_invalid_response", "invalid bridge json") from exc
            if not isinstance(data, dict):
                raise PluginRpcError("mc_bridge_invalid_response", "invalid bridge shape")
            return data

        call_kwargs = {}
        try:
            sig = inspect.signature(self.client.node_call)
        except (TypeError, ValueError):
            sig = None
        if sig is not None and (
            "timeout" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        ):
            call_kwargs["timeout"] = rpc_timeout
        data = await self.client.node_call(action, params, **call_kwargs)
        self.node_online = True
        return data

    async def sync_status(self) -> bool:
        """Best-effort sync of mc.status; returns True when an authoritative snapshot applied."""
        if not self.enabled:
            return False
        seq = self._snapshot_seq
        async with self._sync_lock:
            if not self.enabled:
                return False
            try:
                data = await self._call_bridge("mc.status", {})
            except PluginRpcError as exc:
                if exc.code in {"node_disconnected", "node_not_dispatched"}:
                    self.node_online = False
                return False
            if isinstance(data, dict) and self.enabled:
                bare_stale = (
                    self._has_snapshot and "snapshot" not in data and "updated_at" not in data
                )
                allow_snapshot = (self._snapshot_seq == seq) and not bare_stale
                await self._apply_status_data(data, allow_snapshot=allow_snapshot)
                return bool(allow_snapshot and ("snapshot" in data or "connected" in data))
        return False

    async def _on_connect(self, welcome: dict[str, Any]) -> None:
        self._last_snapshot_report = None
        self._last_activity_report = None
        if "enabled" in welcome:
            self.enabled = bool(welcome["enabled"])
        await self.brain.load_waypoints()
        if self.enable_brain:
            self.brain.start()
        await self._push_client_status()
        await self.sync_status()
        await self.brain.flush_progression_milestones()
        await self.brain.flush_pending_ledger_consumes()

    async def _on_node_event(self, frame: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(frame, dict):
            return
        self.node_online = True
        event_name = frame.get("event")
        payload = frame.get("payload") if isinstance(frame.get("payload"), dict) else {}
        if event_name == "mc.snapshot":
            snap = await self.update_snapshot(payload)
            # Always process local state and milestones. Movement bursts can
            # otherwise fill the shared FIFO with status + activity pairs
            # and disconnect the plugin in the middle of an action.
            report = (
                snap.connected,
                self.bridge_ready,
                self.paused,
                self.mc_enabled,
                self.mc_configured,
                snap.active_task,
                snap.dimension,
                snap.in_water,
                snap.in_shelter,
                snap.sky_exposed,
                snap.combat_mode,
                snap.guard_target,
                snap.is_sleeping,
                snap.health,
                snap.food,
                snap.time_of_day,
                snap.recent_chat_or_sign,
                tuple(snap.nearby_players),
                tuple(snap.reflex_modes),
            )
            now = float(self.clock())
            if (
                report == self._last_snapshot_report
                and 0 <= now - self._last_snapshot_report_at < 0.25
            ):
                return
            self._last_snapshot_report = report
            self._last_snapshot_report_at = now
            await self._push_status_and_activity()
        elif event_name == "mc.milestone":
            raw_type = payload.get("event_type") or payload.get("type") or "mc_milestone"
            clean_type = _sanitize_text(str(raw_type), max_tokens=16) or "mc_milestone"
            raw_imp = payload.get("importance", "normal")
            importance: Literal["low", "normal", "high"] = (
                raw_imp if raw_imp in ("low", "normal", "high") else "normal"
            )
            event_data = (
                dict(payload["payload"])
                if isinstance(payload.get("payload"), dict)
                else {
                    k: v
                    for k, v in payload.items()
                    if k not in {"event_type", "type", "importance", "event_id"}
                }
            )
            business_key = payload.get("event_id") or frame.get("id")
            if clean_type == "mc_low_food" and not self._should_forward_low_food(event_data):
                return
            if clean_type in {"mc_health_alert", "mc_death"}:
                self._last_health_alert_at = float(self.clock())
            await self._emit_milestone(
                clean_type,
                event_data,
                importance=importance,
                business_key=str(business_key) if business_key else None,
            )
            if clean_type == "mc_idle_disconnected":
                await self._handle_idle_disconnected_milestone(event_data)
            elif clean_type in _BRAIN_MILESTONE_EVENTS:
                self.brain.on_milestone(clean_type, event_data)

    async def _execute_disconnect_teardown(self, *, reason: str) -> None:
        self.session_intent = ""
        self.planner_session = False
        self._last_low_food_emit_at = -1e9
        await self._emit_milestone(
            "mc_disconnected",
            {"activity": self.snapshot.activity},
            importance="normal",
        )
        await self.brain.flush_session_recap(reason=reason)
        self.brain.on_disconnect()
        await self.brain.flush_stall_alert()
        if self.client.connected:
            await self._push_client_status()

    async def _finalize_node_disconnect_after_grace(self, grace_seconds: float) -> None:
        try:
            if grace_seconds > 0.0:
                await asyncio.sleep(grace_seconds)
            if self.node_online and self.snapshot.connected:
                self._in_node_disconnect_grace = False
                self._grace_prev_connected = False
                return
            self._in_node_disconnect_grace = False
            self._grace_prev_connected = False
            await self._execute_disconnect_teardown(reason="node_disconnected")
        except asyncio.CancelledError:
            raise
        finally:
            if self._node_disconnect_grace_task is asyncio.current_task():
                self._node_disconnect_grace_task = None

    async def _on_node_state(self, connected: bool) -> None:
        if connected:
            self._cancel_node_disconnect_grace()
            self._in_node_disconnect_grace = False
            self.node_online = True
            if self.enabled:
                authoritative = await self.sync_status()
                if self._grace_prev_connected and not self.snapshot.connected:
                    if authoritative:
                        self._grace_prev_connected = False
                        await self._execute_disconnect_teardown(reason="node_disconnected")
                    else:
                        grace = max(0.0, float(self.brain.config.node_disconnect_grace_seconds))
                        if grace > 0.0:
                            self._in_node_disconnect_grace = True
                            self._node_disconnect_grace_task = asyncio.create_task(
                                self._finalize_node_disconnect_after_grace(grace),
                                name="mc-node-disconnect-grace",
                            )
                        else:
                            self._grace_prev_connected = False
                            await self._execute_disconnect_teardown(reason="node_disconnected")
            else:
                if self._grace_prev_connected:
                    self._grace_prev_connected = False
                    await self._execute_disconnect_teardown(reason="node_disconnected")
                await self._stop_remote_goal_best_effort()
            return
        self.node_online = False
        self._last_snapshot_report = None
        self._last_activity_report = None
        self.bridge_ready = False
        was_connected = self.snapshot.connected or self._grace_prev_connected
        if was_connected:
            grace = max(0.0, float(self.brain.config.node_disconnect_grace_seconds))
            if grace > 0.0:
                self._cancel_node_disconnect_grace()
                self._grace_prev_connected = True
                self._in_node_disconnect_grace = True
                self.apply_snapshot(
                    {"connected": False, "bridge_ready": False, "activity": "节点连接断开"}
                )
                self._node_disconnect_grace_task = asyncio.create_task(
                    self._finalize_node_disconnect_after_grace(grace),
                    name="mc-node-disconnect-grace",
                )
            else:
                self._in_node_disconnect_grace = False
                self._grace_prev_connected = False
                await self.update_snapshot(
                    {"connected": False, "bridge_ready": False, "activity": "节点连接断开"}
                )
        self.brain.on_state_change()
        if self.client.connected:
            await self._push_client_status()
            await self.client.report_activity("", disconnected=True)

    async def _stop_remote_goal_best_effort(self) -> None:
        try:
            # Cancel motion on a module switch without latching a player command.
            res = await self._call_bridge("mc.dispatch_goal", {"action_type": "idle"})
            if not isinstance(res, dict) or not res.get("ok"):
                log.warning("event=mc_module_stop_not_confirmed")
        except PluginRpcError:
            log.warning("event=mc_module_stop_not_confirmed")

    async def _on_switch(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self._last_snapshot_report = None
        self._last_activity_report = None
        self.brain.on_state_change()
        if not self.enabled:
            if self.client.connected:
                await self.client.report_activity("", disconnected=True)
            await self._stop_remote_goal_best_effort()
        else:
            await self.sync_status()
