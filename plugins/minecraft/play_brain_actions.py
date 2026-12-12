"""Action dispatch, outcome formatting, decision execution, and fallback for `McPlayBrain`."""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from hakimi_plugin_sdk import PluginRpcError

from .play_brain_models import (
    _ATTACKABLE_HOSTILE_MOBS,
    _BLOCK_TYPE_RE,
    _CHAINABLE_ACTIONS,
    _FARM_MODES,
    _GOTO_RELAY_PLAN_PREFIX,
    _HUNTABLE_MOBS,
    _INTERACT_MODES,
    _ITEM_NAME_RE,
    _LOCAL_EVADE_KEYWORDS,
    _LOCAL_FOLLOW_KEYWORDS,
    _LOCAL_GREETING_KEYWORDS,
    _LOCAL_GUARD_KEYWORDS,
    _LOCAL_STOP_KEYWORDS,
    _MINE_MODES,
    _PARTIAL_PROGRESS_REASONS,
    _PLAYER_NAME_RE,
    _SHELTER_BLOCKED_REASONS,
    _SMELT_MODES,
    _TARGET_Y_UNSET,
    McBrainDecision,
    _is_threat_interrupt_reason,
    _sanitize_chat_say,
    _sanitize_text,
    normalize_dimension,
    normalize_item_alias,
)

log = logging.getLogger("hakimi_plugin_minecraft")

_PLACE_WAYPOINT_MAP: dict[str, str] = {
    "chest": "chest",
    "barrel": "chest",
    "furnace": "furnace",
    "smoker": "furnace",
    "blast_furnace": "furnace",
    "crafting_table": "workbench",
}


def _strip_mc_namespace(raw: str) -> str:
    return normalize_item_alias(raw)


@dataclass(slots=True)
class _ActionContext:
    decision: McBrainDecision
    snap: Any
    speaking_player: str
    cur_dim: str


@dataclass(slots=True)
class _ActionExecutionResult:
    action_ok: bool = False
    partial_progress: bool = False
    outcome_note: str = ""
    last_res: dict[str, Any] | None = None
    waypoints_dirty: bool = False
    shelter_guarded: bool = False
    relay_terminated: bool = False


class GotoRelayHandler:
    """Segmented waypoint relay and stall/progress tracker for `goto` actions."""

    @staticmethod
    def compute_waypoint(
        config: Any,
        cur_pos: tuple[float, float, float],
        target: tuple[float, float, float],
    ) -> tuple[tuple[float, float, float], bool]:
        """Compute next safe goto waypoint using XZ-first progress, then Y convergence."""
        cx, cy, cz = cur_pos
        tx, ty, tz = target
        seg_len = max(16.0, min(64.0, float(config.goto_segment_distance)))
        y_horiz_thresh = max(4.0, float(config.goto_y_converge_horiz))
        dist = math.dist(cur_pos, target)
        if dist <= seg_len:
            return target, False
        dx = tx - cx
        dy = ty - cy
        dz = tz - cz
        horiz = math.hypot(dx, dz)
        if horiz > seg_len:
            ratio = seg_len / horiz
            way_x = float(round(cx + dx * ratio))
            way_z = float(round(cz + dz * ratio))
            way_y = float(round(cy))
            return (way_x, way_y, way_z), True
        if horiz > y_horiz_thresh:
            return (float(round(tx)), float(round(cy)), float(round(tz))), True
        step_y = max(-seg_len, min(seg_len, dy))
        way_y = float(round(cy + step_y))
        return (float(round(tx)), way_y, float(round(tz))), True

    @staticmethod
    def _init_or_resume_relay(
        brain: Any,
        cur_pos: tuple[float, float, float],
        target: tuple[float, float, float],
        dist: float,
        cur_horiz: float,
        cur_dim: str,
    ) -> tuple[dict[str, Any], bool]:
        existing_relay = brain._goto_relay
        norm_dim = normalize_dimension(cur_dim) or "overworld"
        same_relay = (
            isinstance(existing_relay, dict)
            and (normalize_dimension(existing_relay.get("dimension")) or "overworld") == norm_dim
            and isinstance(existing_relay.get("target"), tuple)
            and math.dist(existing_relay["target"], target) <= 3.0
        )
        if same_relay and isinstance(existing_relay, dict):
            return existing_relay, True
        return (
            {
                "target": target,
                "dimension": norm_dim,
                "segments": 0,
                "stalls": 0,
                "best_dist": dist,
                "best_horiz": cur_horiz,
                "auto_plan": "",
                "auto_continue": False,
            },
            False,
        )

    @staticmethod
    def _extract_post_position(
        brain: Any,
        goto_res: dict[str, Any] | None,
        cur_pos: tuple[float, float, float],
    ) -> tuple[float, float, float] | None:
        snap_pos_after: tuple[float, float, float] | None = None
        if isinstance(goto_res, dict):
            if isinstance(goto_res.get("snapshot"), dict):
                snap_pos_after = brain._extract_pos_tuple(goto_res["snapshot"].get("pos"))
            if snap_pos_after is None and goto_res.get("pos") is not None:
                snap_pos_after = brain._extract_pos_tuple(goto_res.get("pos"))
        if snap_pos_after is None:
            live_pos = brain._extract_pos_tuple(getattr(brain.plugin.snapshot, "pos", None))
            if live_pos is not None and math.dist(live_pos, cur_pos) > 0.05:
                snap_pos_after = live_pos
        return snap_pos_after

    @staticmethod
    def _evaluate_progress(
        *,
        cur_pos: tuple[float, float, float],
        target: tuple[float, float, float],
        waypoint: tuple[float, float, float],
        dist: float,
        cur_horiz: float,
        prev_best: float,
        prev_best_horiz: float,
        same_relay: bool,
        prev_start_pos: Any,
        snap_pos_after: tuple[float, float, float] | None,
        action_ok: bool,
        moved_int: int | None,
    ) -> tuple[float, float, bool]:
        rem_horiz = cur_horiz
        if snap_pos_after is not None:
            rem_dist = math.dist(snap_pos_after, target)
            rem_horiz = math.hypot(
                target[0] - snap_pos_after[0],
                target[2] - snap_pos_after[2],
            )
            progressed = (rem_dist <= prev_best - 3.0) or (rem_horiz <= prev_best_horiz - 3.0)
            return rem_dist, rem_horiz, progressed
        if action_ok and moved_int is not None:
            rem_dist = max(0.0, dist - float(moved_int))
            rem_horiz = max(0.0, cur_horiz - float(moved_int))
            return rem_dist, rem_horiz, moved_int >= 4
        if action_ok:
            stuck_same_origin = (
                same_relay
                and isinstance(prev_start_pos, tuple)
                and math.dist(cur_pos, prev_start_pos) < 3.0
            )
            rem_dist = dist if stuck_same_origin else math.dist(waypoint, target)
            rem_horiz = (
                cur_horiz
                if stuck_same_origin
                else math.hypot(target[0] - waypoint[0], target[2] - waypoint[2])
            )
            progressed = (not stuck_same_origin) and (
                (rem_dist <= prev_best - 3.0) or (rem_horiz <= prev_best_horiz - 3.0)
            )
            return rem_dist, rem_horiz, progressed
        return dist, rem_horiz, False

    def _handle_segmented_or_partial(
        self,
        brain: Any,
        *,
        relay: dict[str, Any],
        same_relay: bool,
        prev_start_pos: Any,
        cur_pos: tuple[float, float, float],
        target: tuple[float, float, float],
        waypoint: tuple[float, float, float],
        is_segmented: bool,
        is_l0_partial: bool,
        dist: float,
        cur_horiz: float,
        max_segments: int,
        max_stalls: int,
        goto_res: dict[str, Any] | None,
        action_ok: bool,
        res_reason: str,
        target_coords: str,
        way_coords: str,
        moved_int: int | None,
        snap_pos_after: tuple[float, float, float] | None,
    ) -> _ActionExecutionResult:
        relay["segments"] = int(relay.get("segments") or 0) + 1
        prev_best = float(relay.get("best_dist", dist))
        prev_best_horiz = float(relay.get("best_horiz", cur_horiz))
        effective_ok = action_ok or is_l0_partial
        rem_dist, rem_horiz, progressed = self._evaluate_progress(
            cur_pos=cur_pos,
            target=target,
            waypoint=waypoint,
            dist=dist,
            cur_horiz=cur_horiz,
            prev_best=prev_best,
            prev_best_horiz=prev_best_horiz,
            same_relay=same_relay,
            prev_start_pos=prev_start_pos,
            snap_pos_after=snap_pos_after,
            action_ok=effective_ok,
            moved_int=moved_int,
        )
        auto_plan = f"{_GOTO_RELAY_PLAN_PREFIX}{target_coords})"
        partial_note = brain._format_goto_partial_outcome(
            is_segmented=is_segmented,
            moved_int=moved_int,
            target_coords=target_coords,
            way_coords=way_coords,
            rem_dist=rem_dist,
        )
        if action_ok and rem_dist <= 4.5:
            brain._goto_relay = None
            return _ActionExecutionResult(
                action_ok=True,
                outcome_note=f"goto:({target_coords})",
                last_res=goto_res,
            )
        if effective_ok and progressed:
            relay["best_dist"] = min(prev_best, rem_dist)
            relay["best_horiz"] = min(prev_best_horiz, rem_horiz)
            relay["stalls"] = 0
            if relay["segments"] >= max_segments:
                brain._goto_relay = None
                return _ActionExecutionResult(
                    action_ok=False,
                    outcome_note="goto:relay_limit_reached",
                    last_res=goto_res,
                    relay_terminated=True,
                )
            relay["auto_plan"] = auto_plan
            relay["auto_continue"] = True
            brain._goto_relay = relay
            return _ActionExecutionResult(
                action_ok=action_ok,
                partial_progress=True,
                outcome_note=partial_note,
                last_res=goto_res,
            )
        relay["stalls"] = int(relay.get("stalls") or 0) + 1
        relay["auto_continue"] = False
        if relay["stalls"] >= max_stalls:
            brain._goto_relay = None
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note="goto:relay_stalled",
                last_res=goto_res,
                relay_terminated=True,
            )
        if action_ok:
            relay["auto_plan"] = auto_plan
            brain._goto_relay = relay
            return _ActionExecutionResult(
                action_ok=True,
                outcome_note=partial_note,
                last_res=goto_res,
            )
        brain._goto_relay = relay
        outcome_note = f"goto:{res_reason[:32]}" if res_reason else "goto:failed"
        return _ActionExecutionResult(
            action_ok=False,
            outcome_note=outcome_note,
            last_res=goto_res,
        )

    @staticmethod
    def _handle_direct_goto(
        brain: Any,
        *,
        relay: dict[str, Any],
        same_relay: bool,
        max_stalls: int,
        goto_res: dict[str, Any] | None,
        action_ok: bool,
        res_reason: str,
        target_coords: str,
    ) -> _ActionExecutionResult:
        if action_ok:
            brain._goto_relay = None
            return _ActionExecutionResult(
                action_ok=True,
                outcome_note=f"goto:({target_coords})",
                last_res=goto_res,
            )
        if same_relay:
            relay["stalls"] = int(relay.get("stalls") or 0) + 1
            relay["auto_continue"] = False
            if relay["stalls"] >= max_stalls:
                brain._goto_relay = None
                return _ActionExecutionResult(
                    action_ok=False,
                    outcome_note="goto:relay_stalled",
                    last_res=goto_res,
                    relay_terminated=True,
                )
            brain._goto_relay = relay
            outcome_note = f"goto:{res_reason[:32]}" if res_reason else "goto:failed"
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note=outcome_note,
                last_res=goto_res,
            )
        outcome_note = f"goto:{res_reason[:32]}" if res_reason else "goto:failed"
        return _ActionExecutionResult(
            action_ok=False,
            outcome_note=outcome_note,
            last_res=goto_res,
        )

    async def execute(self, brain: Any, ctx: _ActionContext) -> _ActionExecutionResult:
        decision = ctx.decision
        cur_pos = brain._extract_pos_tuple(getattr(ctx.snap, "pos", None))
        if not (
            cur_pos is not None
            and abs(decision.x) <= 30_000_000
            and abs(decision.z) <= 30_000_000
            and -2048 <= decision.y <= 2048
        ):
            log.warning("event=mc_brain_goto_rejected reason=invalid_pos_or_bounds")
            return _ActionExecutionResult(outcome_note="goto:invalid_pos_or_bounds")

        target = (float(decision.x), float(decision.y), float(decision.z))
        dist = math.dist(target, cur_pos)
        if dist > brain.config.max_goto_distance:
            brain._goto_relay = None
            log.warning(
                "event=mc_brain_goto_rejected reason=distance_exceeded dist=%.1f",
                dist,
            )
            return _ActionExecutionResult(
                outcome_note=f"goto:distance_exceeded({int(round(dist))}m)"
            )

        cur_horiz = math.hypot(target[0] - cur_pos[0], target[2] - cur_pos[2])
        relay, same_relay = self._init_or_resume_relay(
            brain, cur_pos, target, dist, cur_horiz, ctx.cur_dim
        )
        max_segments = max(1, int(brain.config.max_goto_relay_segments))
        max_stalls = max(1, int(brain.config.max_goto_relay_stalls))
        if same_relay and int(relay.get("segments") or 0) >= max_segments:
            brain._goto_relay = None
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note="goto:relay_limit_reached",
                relay_terminated=True,
            )

        waypoint, is_segmented = brain._compute_goto_relay_waypoint(cur_pos, target)
        y_horiz_thresh = max(4.0, float(brain.config.goto_y_converge_horiz))
        goto_params: dict[str, Any] = {
            "action_type": "goto",
            "x": float(waypoint[0]),
            "y": float(waypoint[1]),
            "z": float(waypoint[2]),
        }
        if is_segmented and cur_horiz > y_horiz_thresh:
            goto_params["xz_only"] = True
        goto_res = await brain._dispatch_goal_result(goto_params)
        action_ok = brain._receipt_ok(goto_res)
        res_reason = str(goto_res.get("reason") or "").strip() if isinstance(goto_res, dict) else ""
        target_coords = f"{int(round(target[0]))},{int(round(target[1]))},{int(round(target[2]))}"
        way_coords = (
            f"{int(round(waypoint[0]))},{int(round(waypoint[1]))},{int(round(waypoint[2]))}"
        )
        raw_moved = goto_res.get("moved_blocks") if isinstance(goto_res, dict) else None
        moved_int = (
            raw_moved
            if isinstance(raw_moved, int) and not isinstance(raw_moved, bool) and raw_moved >= 0
            else None
        )
        snap_pos_after = self._extract_post_position(brain, goto_res, cur_pos)
        is_l0_partial = bool(
            isinstance(goto_res, dict)
            and goto_res.get("partial") is True
            and (action_ok or res_reason == "goto_partial_progress")
        )
        prev_start_pos = relay.get("last_start_pos")
        relay["last_start_pos"] = cur_pos

        if (not action_ok) and _is_threat_interrupt_reason(res_reason):
            if is_segmented or same_relay:
                brain._goto_relay = relay
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note=f"goto:{res_reason[:32]}",
                last_res=goto_res,
            )
        if is_segmented or is_l0_partial:
            return self._handle_segmented_or_partial(
                brain,
                relay=relay,
                same_relay=same_relay,
                prev_start_pos=prev_start_pos,
                cur_pos=cur_pos,
                target=target,
                waypoint=waypoint,
                is_segmented=is_segmented,
                is_l0_partial=is_l0_partial,
                dist=dist,
                cur_horiz=cur_horiz,
                max_segments=max_segments,
                max_stalls=max_stalls,
                goto_res=goto_res,
                action_ok=action_ok,
                res_reason=res_reason,
                target_coords=target_coords,
                way_coords=way_coords,
                moved_int=moved_int,
                snap_pos_after=snap_pos_after,
            )
        return self._handle_direct_goto(
            brain,
            relay=relay,
            same_relay=same_relay,
            max_stalls=max_stalls,
            goto_res=goto_res,
            action_ok=action_ok,
            res_reason=res_reason,
            target_coords=target_coords,
        )


_GOTO_RELAY_HANDLER = GotoRelayHandler()


class _PlayBrainActionsMixin:
    """Mixin providing bridge goal dispatch, outcome formatting, and Layer 2 decision apply."""

    async def _dispatch_goal_result(self, params: dict[str, Any]) -> dict[str, Any] | None:
        try:
            res = await self.plugin._call_bridge("mc.dispatch_goal", params)
            if isinstance(res, dict):
                self.plugin.ingest_rpc_snapshot(res)
                if getattr(self.plugin, "_pending_disconnect_drop", False):
                    await self.plugin.flush_pending_disconnect()
                return res
            return {}
        except PluginRpcError as exc:
            log.warning(
                "event=mc_brain_dispatch_failed action=%s code=%s",
                params.get("action_type"),
                exc.code,
            )
            return None

    async def _dispatch_goal_safe(self, params: dict[str, Any]) -> bool:
        return (await self._dispatch_goal_result(params)) is not None

    @staticmethod
    def _has_partial_progress(
        res: dict[str, Any] | None,
        *,
        count_keys: tuple[str, ...] = (),
        require_steps: bool = False,
        allow_furnace_remaining: bool = False,
    ) -> bool:
        if not isinstance(res, dict) or res.get("ok") is True:
            return False
        reason = str(res.get("reason") or "").strip().lower()
        marked_partial = res.get("partial") is True or reason in _PARTIAL_PROGRESS_REASONS
        if not marked_partial:
            return False
        if require_steps:
            steps = res.get("steps_completed")
            if isinstance(steps, list) and len(steps) > 0:
                return True
        for key in count_keys:
            val = res.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return True
        if allow_furnace_remaining:
            rem = res.get("remaining_in_furnace")
            if isinstance(rem, int) and not isinstance(rem, bool) and rem > 0:
                return True
        return False

    def _record_station_pos_from_res(
        self,
        res: dict[str, Any] | None,
        cur_dim: str,
        *,
        default_wp_name: str = "",
        action_ok: bool = True,
        explicit_place: bool = False,
    ) -> bool:
        if not isinstance(res, dict) or not action_ok:
            return False
        dirty = False
        temp_station = ""
        if res.get("furnace_pos") is not None:
            st_dirty, is_temp = self.record_station_waypoint(
                "furnace", res.get("furnace_pos"), dimension=cur_dim, explicit_place=explicit_place
            )
            if st_dirty:
                dirty = True
            if is_temp:
                temp_station = "furnace"
        if res.get("workbench_pos") is not None:
            st_dirty, is_temp = self.record_station_waypoint(
                "workbench",
                res.get("workbench_pos"),
                dimension=cur_dim,
                explicit_place=explicit_place,
            )
            if st_dirty:
                dirty = True
            if is_temp:
                temp_station = "crafting_table"
        if res.get("station_pos") is not None:
            raw_type = _strip_mc_namespace(str(res.get("station_type") or "").strip().lower())
            wp_name = _PLACE_WAYPOINT_MAP.get(raw_type, default_wp_name)
            if wp_name in ("workbench", "furnace"):
                st_dirty, is_temp = self.record_station_waypoint(
                    wp_name,
                    res.get("station_pos"),
                    dimension=cur_dim,
                    explicit_place=explicit_place,
                )
                if st_dirty:
                    dirty = True
                if is_temp:
                    temp_station = raw_type or (
                        "crafting_table" if wp_name == "workbench" else "furnace"
                    )
            elif wp_name and self.record_waypoint(
                wp_name, res.get("station_pos"), dimension=cur_dim
            ):
                dirty = True
        if temp_station:
            self._camp.recent_temp_station = temp_station
        return dirty

    @staticmethod
    def _format_gather_outcome(
        res: dict[str, Any] | None,
        action: str,
        block: str,
        *,
        upward_staircase: bool = False,
    ) -> str:
        if not isinstance(res, dict):
            return ""
        res_dir = str(res.get("direction") or "").strip().lower()
        is_upward = action == "mine" and (
            upward_staircase or res.get("reached_surface") is True or res_dir == "up"
        )
        if is_upward:
            steps = res.get("steps_completed")
            steps_int = (
                steps
                if isinstance(steps, int) and not isinstance(steps, bool) and steps > 0
                else None
            )
            cy = res.get("current_y")
            cy_int = cy if isinstance(cy, int) and not isinstance(cy, bool) else None
            if res.get("ok") is True:
                if res.get("reached_surface") is True:
                    if cy_int is not None:
                        return f"mine:ascend_surface(Y={cy_int})"[:80]
                    return "mine:ascend_surface"
                parts: list[str] = []
                if steps_int is not None:
                    parts.append(f"{steps_int}steps")
                if cy_int is not None:
                    parts.append(f"Y={cy_int}")
                detail = ",".join(parts) if parts else "ok"
                return f"mine:staircase_up({detail})"[:80]
            collected_raw = res.get("collected_count")
            has_progress = steps_int is not None or (
                isinstance(collected_raw, int)
                and not isinstance(collected_raw, bool)
                and collected_raw > 0
            )
            if res.get("partial") is True and has_progress:
                parts = []
                if steps_int is not None:
                    parts.append(f"{steps_int}steps")
                if cy_int is not None:
                    parts.append(f"Y={cy_int}")
                parts.append("partial")
                return f"mine:staircase_up({','.join(parts)})"[:80]
        collected = res.get("collected_count")
        has_collected = (
            isinstance(collected, int) and not isinstance(collected, bool) and collected > 0
        )
        uncollected = res.get("uncollected_count")
        drop_suffix = (
            f"(drop_left={uncollected})"
            if isinstance(uncollected, int)
            and not isinstance(uncollected, bool)
            and uncollected > 0
            else ""
        )
        target = str(res.get("block") or block or "block").strip()
        if res.get("ok") is True:
            if has_collected:
                return f"{action}:{target}x{collected}{drop_suffix}"[:80]
            return f"{action}:{target}{drop_suffix}"[:80]
        if res.get("partial") is True and has_collected:
            return f"{action}:{target}x{collected}(partial){drop_suffix}"[:80]
        reason = res.get("reason")
        if reason == "tool_tier_too_low":
            req_tool = str(res.get("required_tool") or "").strip()
            if _ITEM_NAME_RE.fullmatch(req_tool):
                return f"{action}:need_{req_tool}"
        if isinstance(reason, str) and reason.strip():
            return f"{action}:{reason.strip()[:32]}"
        return ""

    @staticmethod
    def _format_attack_outcome(res: dict[str, Any] | None, target_mob: str) -> str:
        if not isinstance(res, dict):
            return ""
        killed = res.get("killed_count")
        if not (isinstance(killed, int) and not isinstance(killed, bool)):
            killed = res.get("attacked_count")
        has_killed = isinstance(killed, int) and not isinstance(killed, bool) and killed > 0
        mob = str(res.get("target_mob") or target_mob or "hostile").strip()
        if res.get("ok") is True:
            if has_killed:
                return f"attacked:{mob}x{killed}"[:80]
            return f"attacked:{mob}"[:80]
        if res.get("partial") is True and has_killed:
            return f"attack:{mob}x{killed}(partial)"[:80]
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"attack:{reason.strip()[:32]}"
        return ""

    @staticmethod
    def _format_farm_outcome(res: dict[str, Any] | None, mode: str) -> str:
        if not isinstance(res, dict):
            return ""
        harvested = res.get("harvested_count")
        planted = res.get("planted_count")
        h_int = harvested if isinstance(harvested, int) and not isinstance(harvested, bool) else 0
        p_int = planted if isinstance(planted, int) and not isinstance(planted, bool) else 0
        if res.get("ok") is True:
            if h_int > 0 or p_int > 0:
                return f"farmed:{mode}:h{h_int}/p{p_int}"[:80]
            return f"farmed:{mode}:ok"[:80]
        if res.get("partial") is True and (h_int > 0 or p_int > 0):
            return f"farm:{mode}:h{h_int}/p{p_int}(partial)"[:80]
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"farm:{reason.strip()[:32]}"
        return ""

    @staticmethod
    def _format_interact_outcome(res: dict[str, Any] | None, mode: str) -> str:
        if not isinstance(res, dict):
            return ""
        if res.get("ok") is True:
            if mode == "throw_eye":
                raw_heading = res.get("heading")
                clean_heading = ""
                if isinstance(raw_heading, str) and raw_heading.strip():
                    clean_heading = _sanitize_text(raw_heading.strip(), max_tokens=6)[:12]
                elif (
                    isinstance(raw_heading, (int, float))
                    and not isinstance(raw_heading, bool)
                    and math.isfinite(float(raw_heading))
                ):
                    clean_heading = str(round(float(raw_heading), 1))
                raw_bearing = res.get("bearing_deg")
                bearing_val = (
                    round(float(raw_bearing), 1)
                    if isinstance(raw_bearing, (int, float))
                    and not isinstance(raw_bearing, bool)
                    and math.isfinite(float(raw_bearing))
                    else None
                )
                if clean_heading and bearing_val is not None:
                    return f"interact:throw_eye:{clean_heading}({bearing_val:g}deg)"[:80]
                if clean_heading:
                    return f"interact:throw_eye:heading={clean_heading}"[:80]
                if bearing_val is not None:
                    return f"interact:throw_eye:bearing={bearing_val:g}deg"[:80]
            return f"interact:{mode}:ok"[:80]
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"interact:{mode}:{reason.strip()[:28]}"[:80]
        return f"interact:{mode}:failed"[:80]

    @staticmethod
    def _format_hunt_outcome(res: dict[str, Any] | None, target_mob: str) -> str:
        if not isinstance(res, dict):
            return ""
        if res.get("ok") is True:
            hunted = res.get("hunted_count")
            mob = str(res.get("target_mob") or target_mob or "mob").strip()
            if isinstance(hunted, int) and not isinstance(hunted, bool) and hunted > 0:
                return f"hunted:{mob}x{hunted}"
            return f"hunted:{mob}"
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"hunt:{reason.strip()[:32]}"
        return ""

    @staticmethod
    def _format_sleep_outcome(res: dict[str, Any] | None) -> str:
        if not isinstance(res, dict):
            return ""
        if res.get("ok") is True:
            return "slept:home"
        detail = str(res.get("sleep_error_detail") or res.get("reason") or "").strip()
        if not detail:
            return ""
        suffix = ""
        if res.get("placed_bed") is True:
            if res.get("bed_reclaimed") is True:
                suffix = "(bed_reclaimed)"
            else:
                raw_bpos = res.get("bed_pos")
                if (
                    isinstance(raw_bpos, (list, tuple))
                    and len(raw_bpos) == 3
                    and all(
                        isinstance(v, (int, float))
                        and not isinstance(v, bool)
                        and math.isfinite(float(v))
                        for v in raw_bpos
                    )
                ):
                    bx, by, bz = (
                        int(round(float(raw_bpos[0]))),
                        int(round(float(raw_bpos[1]))),
                        int(round(float(raw_bpos[2]))),
                    )
                    suffix = f"(placed_bed@{bx},{by},{bz})"
                else:
                    suffix = "(placed_bed)"
        elif res.get("bed_reclaimed") is True:
            suffix = "(bed_reclaimed)"
        return f"sleep:{detail[:32]}{suffix}"[:80]

    @staticmethod
    def _format_chest_outcome(res: dict[str, Any] | None, mode: str, item_name: str) -> str:
        if not isinstance(res, dict):
            return ""
        if res.get("ok") is True:
            if mode == "inspect":
                items = res.get("chest_summary")
                if isinstance(items, list) and items:
                    return f"chest:{','.join(str(x) for x in items[:4])}"[:80]
                return "chest:empty"
            moved = res.get("moved_count")
            itm = str(res.get("item_name") or item_name or "items").strip()
            if isinstance(moved, int) and not isinstance(moved, bool) and moved > 0:
                return f"chest:{mode}:{itm}x{moved}"
            return f"chest:{mode}:ok"
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"chest:{reason.strip()[:32]}"
        return ""

    @staticmethod
    def _format_drop_junk_outcome(res: dict[str, Any] | None) -> str:
        if not isinstance(res, dict):
            return ""
        if res.get("ok") is True:
            tossed = res.get("tossed_count")
            free = res.get("free_slots")
            free_part = (
                f",free={free}"
                if isinstance(free, int) and not isinstance(free, bool) and free >= 0
                else ""
            )
            if isinstance(tossed, int) and not isinstance(tossed, bool) and tossed > 0:
                raw_items = res.get("tossed_items")
                preview = ""
                if isinstance(raw_items, list) and raw_items:
                    safe_items = [
                        _sanitize_text(str(it), max_tokens=8)[:24]
                        for it in raw_items[:2]
                        if isinstance(it, str) and it.strip()
                    ]
                    if safe_items:
                        preview = f":{','.join(safe_items)}"
                return f"dropped_junk:{tossed}{preview}{free_part}"[:80]
            return f"dropped_junk:ok{free_part}"[:80]
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"drop_junk:{reason.strip()[:32]}"
        return ""

    @staticmethod
    def _format_place_outcome(res: dict[str, Any] | None, item_name: str) -> str:
        if not isinstance(res, dict):
            return ""
        if res.get("ok") is True:
            return f"placed:{item_name}"
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"place:{reason.strip()[:32]}"
        return ""

    @staticmethod
    def _format_give_outcome(res: dict[str, Any] | None, target_player: str, item_name: str) -> str:
        if not isinstance(res, dict):
            return ""
        if res.get("ok") is True:
            given = res.get("given_count")
            qty = f"x{given}" if isinstance(given, int) and not isinstance(given, bool) else ""
            return f"gave:{item_name}{qty}@{target_player}"
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"give:{reason.strip()[:32]}"
        return ""

    @staticmethod
    def _format_smelt_outcome(
        res: dict[str, Any] | None,
        item_name: str,
        *,
        mode: str = "smelt",
    ) -> str:
        if not isinstance(res, dict):
            return ""
        raw_missing = res.get("missing_materials")
        if isinstance(raw_missing, list) and raw_missing:
            parts: list[str] = []
            for entry in raw_missing[:4]:
                if isinstance(entry, dict):
                    mat = str(entry.get("item") or "").strip()
                    shortfall = entry.get("shortfall")
                    if (
                        _ITEM_NAME_RE.fullmatch(mat)
                        and isinstance(shortfall, int)
                        and shortfall > 0
                    ):
                        parts.append(f"{mat}x{shortfall}")
            if parts:
                return f"missing:{','.join(parts)}"
        smelted = res.get("smelted_count")
        smelted_int = smelted if isinstance(smelted, int) and not isinstance(smelted, bool) else 0
        rem = res.get("remaining_in_furnace")
        rem_int = rem if isinstance(rem, int) and not isinstance(rem, bool) and rem > 0 else 0
        rem_suffix = f"(rem={rem_int})" if rem_int > 0 else ""
        out_item = str(res.get("output_item") or item_name or "item").strip()
        if res.get("ok") is True:
            if mode == "status":
                return f"smelt:status:rem={rem_int}"[:80]
            if smelted_int > 0:
                return f"smelted:{out_item}x{smelted_int}{rem_suffix}"[:80]
            if mode == "collect":
                return f"smelt:collect:empty{rem_suffix}"[:80]
            return f"smelt:ok{rem_suffix}"[:80]
        if res.get("partial") is True and (smelted_int > 0 or rem_int > 0):
            if smelted_int > 0:
                return f"smelt:partial:{out_item}x{smelted_int}{rem_suffix}"[:80]
            return f"smelt:partial:{out_item}{rem_suffix}"[:80]
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"smelt:{reason.strip()[:32]}{rem_suffix}"[:80]
        return ""

    @staticmethod
    def _format_shelter_outcome(res: dict[str, Any] | None, mode: str) -> str:
        if not isinstance(res, dict):
            return ""
        if res.get("ok") is True:
            eff = str(res.get("mode") or mode or "enter").strip()
            return "shelter:exited" if eff == "exit" else "shelter:entered"
        reason = res.get("reason")
        if reason == "tool_tier_too_low":
            req_tool = str(res.get("required_tool") or "").strip()
            if _ITEM_NAME_RE.fullmatch(req_tool):
                return f"shelter:need_{req_tool}"
        if isinstance(reason, str) and reason.strip():
            return f"shelter:{reason.strip()[:32]}"
        return ""

    @staticmethod
    def _format_acquire_outcome(res: dict[str, Any] | None, item_name: str) -> str:
        if not isinstance(res, dict):
            return ""
        target = str(res.get("item_name") or item_name or "item").strip()
        steps = res.get("steps_completed")
        step_cnt = len(steps) if isinstance(steps, list) else 0
        if res.get("ok") is True:
            if res.get("already_owned") is True:
                return f"acquire:{target}:already_owned"
            acq = res.get("acquired_count")
            qty = (
                f"x{acq}" if isinstance(acq, int) and not isinstance(acq, bool) and acq > 0 else ""
            )
            suffix = f"({step_cnt}steps)" if step_cnt > 1 else ""
            return f"acquired:{target}{qty}{suffix}"[:80]
        reason = str(res.get("reason") or "failed").strip()[:28]
        if reason == "acquire_item_not_supported":
            return f"acquire:unsupported:{target}:use_craft_or_mine"[:80]
        blocker = str(res.get("blocker_item") or "").strip()
        blocker_part = f":{blocker}" if _ITEM_NAME_RE.fullmatch(blocker) else ""
        wood_logs = res.get("wood_shortfall_logs")
        logs_suffix = (
            f",need_logs:{wood_logs}"
            if isinstance(wood_logs, int) and not isinstance(wood_logs, bool) and wood_logs > 0
            else ""
        )
        rem = res.get("remaining_in_furnace")
        furnace_part = (
            f",furnace_rem:{rem}"
            if isinstance(rem, int) and not isinstance(rem, bool) and rem > 0
            else ""
        )
        partial_part = f"(partial:{step_cnt}steps)" if step_cnt > 0 else ""
        return f"acquire:{reason}{blocker_part}{logs_suffix}{furnace_part}{partial_part}"[:80]

    @staticmethod
    def _format_craft_outcome(res: dict[str, Any] | None, item_name: str) -> str:
        if not isinstance(res, dict):
            return ""
        wood_logs = res.get("wood_shortfall_logs")
        logs_suffix = (
            f",need_logs:{wood_logs}"
            if isinstance(wood_logs, int) and not isinstance(wood_logs, bool) and wood_logs > 0
            else ""
        )
        raw_missing = res.get("missing_materials")
        if isinstance(raw_missing, list) and raw_missing:
            parts: list[str] = []
            for entry in raw_missing[:4]:
                if isinstance(entry, dict):
                    mat = str(entry.get("item") or "").strip()
                    shortfall = entry.get("shortfall")
                    if (
                        _ITEM_NAME_RE.fullmatch(mat)
                        and isinstance(shortfall, int)
                        and shortfall > 0
                    ):
                        parts.append(f"{mat}x{shortfall}")
            if parts:
                return f"missing:{','.join(parts)}{logs_suffix}"
        if res.get("ok") is True:
            crafted = res.get("crafted_count")
            if isinstance(crafted, int) and not isinstance(crafted, bool) and crafted > 0:
                return f"crafted:{item_name}x{crafted}"
        reason = res.get("reason")
        if isinstance(reason, str) and reason.strip():
            return f"craft:{reason.strip()[:32]}{logs_suffix}"
        return ""

    @staticmethod
    def _is_bed_item(item_name: str) -> bool:
        norm = str(item_name or "").strip().lower()
        return norm == "bed" or norm.endswith("_bed")

    @staticmethod
    def _inventory_log_count(snap: Any) -> int:
        inv = getattr(snap, "inventory_summary", ()) or ()
        total = 0
        for entry in inv:
            if not isinstance(entry, str) or ":" not in entry:
                continue
            item_id, raw_cnt = entry.split(":", 1)
            item_id = item_id.strip().lower()
            if item_id.endswith(("_log", "_stem", "_wood")) or item_id == "bamboo_block":
                try:
                    total += int(raw_cnt)
                except ValueError:
                    pass
        return total

    @classmethod
    def _inventory_wood_planks_equivalent(cls, snap: Any) -> int:
        inv = getattr(snap, "inventory_summary", ()) or ()
        planks = 0
        for entry in inv:
            if not isinstance(entry, str) or ":" not in entry:
                continue
            item_id, raw_cnt = entry.split(":", 1)
            item_id = item_id.strip().lower()
            if item_id.endswith("_planks"):
                try:
                    planks += int(raw_cnt)
                except ValueError:
                    pass
        return planks + cls._inventory_log_count(snap) * 4

    def _can_acquire_in_shelter(self, snap: Any, item_name: str) -> bool:
        """Allow only in-inventory 2x2 crafts with already-owned materials inside a shelter pit."""
        norm = str(item_name or "").strip().lower()
        if not norm or self._is_bed_item(norm):
            return False
        if norm == "stick":
            return self._inventory_wood_planks_equivalent(snap) >= 2
        if norm == "crafting_table":
            return self._inventory_wood_planks_equivalent(snap) >= 4
        if norm == "torch":
            has_fuel = (
                self._inventory_count(snap, "coal") + self._inventory_count(snap, "charcoal") >= 1
            )
            has_stick = (
                self._inventory_count(snap, "stick") >= 1
                or self._inventory_wood_planks_equivalent(snap) >= 2
            )
            return has_fuel and has_stick
        if norm.endswith("_planks"):
            return self._inventory_log_count(snap) >= 1
        return False

    @staticmethod
    def _extract_pos_tuple(raw: Any) -> tuple[float, float, float] | None:
        if isinstance(raw, dict) and all(k in raw for k in ("x", "y", "z")):
            raw = (raw["x"], raw["y"], raw["z"])
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            vals: list[float] = []
            for v in raw:
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    return None
                fv = float(v)
                if not math.isfinite(fv):
                    return None
                vals.append(fv)
            return (vals[0], vals[1], vals[2])
        return None

    @staticmethod
    def _format_goto_partial_outcome(
        *,
        is_segmented: bool,
        moved_int: int | None,
        target_coords: str,
        way_coords: str,
        rem_dist: float,
    ) -> str:
        if not is_segmented:
            if moved_int is not None:
                return f"goto:partial({moved_int}m)"
            return f"goto:partial({target_coords})"
        rem_int = int(round(rem_dist))
        if moved_int is not None:
            return f"goto:partial({moved_int}m,rem={rem_int}m)"
        return f"goto:partial({way_coords},rem={rem_int}m)"

    def _compute_goto_relay_waypoint(
        self,
        cur_pos: tuple[float, float, float],
        target: tuple[float, float, float],
    ) -> tuple[tuple[float, float, float], bool]:
        """Compute next safe goto waypoint using XZ-first progress, then Y convergence."""
        return GotoRelayHandler.compute_waypoint(self.config, cur_pos, target)

    async def _handle_action_stay(self, _ctx: _ActionContext) -> _ActionExecutionResult:
        res = await self._dispatch_goal_result({"action_type": "stop"})
        action_ok = self._receipt_ok(res)
        outcome_note = (
            f"stay:{str(res['reason'])[:32]}"
            if not action_ok and isinstance(res, dict) and res.get("reason")
            else "stay:ok"
            if action_ok
            else ""
        )
        return _ActionExecutionResult(action_ok=action_ok, outcome_note=outcome_note, last_res=res)

    async def _handle_action_follow(self, ctx: _ActionContext) -> _ActionExecutionResult:
        candidate = ctx.decision.target_player.strip() or ctx.speaking_player.strip()
        if not _PLAYER_NAME_RE.fullmatch(candidate):
            log.warning("event=mc_brain_follow_rejected target=%r", candidate)
            return _ActionExecutionResult(outcome_note="follow:invalid_player")
        res = await self._dispatch_goal_result(
            {"action_type": "follow", "target_player": candidate}
        )
        action_ok = self._receipt_ok(res)
        outcome_note = (
            f"follow:{str(res['reason'])[:32]}"
            if not action_ok and isinstance(res, dict) and res.get("reason")
            else ""
        )
        return _ActionExecutionResult(action_ok=action_ok, outcome_note=outcome_note, last_res=res)

    async def _handle_action_gather_or_mine(self, ctx: _ActionContext) -> _ActionExecutionResult:
        action = ctx.decision.action
        raw_block = ctx.decision.block_type.strip()
        block = _strip_mc_namespace(raw_block).lower() if raw_block else ""
        if (raw_block and not block) or not (_BLOCK_TYPE_RE.fullmatch(block) and len(block) <= 48):
            log.warning("event=mc_brain_block_rejected block=%r", raw_block)
            return _ActionExecutionResult(outcome_note=f"{action}:invalid_block")
        params: dict[str, Any] = {"action_type": action}
        if block:
            params["block_type"] = block
        if ctx.decision.count > 0:
            max_cnt = 16 if action == "mine" else 8
            params["count"] = max(1, min(max_cnt, ctx.decision.count))
        cur_pos = self._extract_pos_tuple(getattr(ctx.snap, "pos", None))
        cur_y = int(math.floor(cur_pos[1])) if cur_pos is not None else None
        mine_mode = ""
        requested_target_y: int | None = None
        if action == "mine":
            if ctx.decision.mode in _MINE_MODES:
                mine_mode = ctx.decision.mode
                params["mode"] = mine_mode
            if ctx.decision.target_y != _TARGET_Y_UNSET and -64 <= ctx.decision.target_y <= 320:
                requested_target_y = ctx.decision.target_y
                params["target_y"] = requested_target_y
        gather_res = await self._dispatch_goal_result(params)
        action_ok = self._receipt_ok(gather_res)
        res_dir = (
            str(gather_res.get("direction") or "").strip().lower()
            if isinstance(gather_res, dict)
            else ""
        )
        reached_surface = (
            action == "mine"
            and isinstance(gather_res, dict)
            and gather_res.get("reached_surface") is True
        )
        is_upward_staircase = action == "mine" and (
            reached_surface
            or res_dir == "up"
            or (
                res_dir != "down"
                and mine_mode == "staircase"
                and requested_target_y is not None
                and cur_y is not None
                and requested_target_y > cur_y
            )
        )
        if action == "mine" and action_ok and reached_surface:
            self._underground_active = False
            self._active_cave_entry = None
            self._active_cave_dim = ""
            self._nav.nav_interrupt_times.clear()
            self._clear_failures_for_action("goto")
            self._clear_failures_for_action("explore")
        count_keys = (
            ("collected_count", "steps_completed") if action == "mine" else ("collected_count",)
        )
        partial_progress = self._has_partial_progress(gather_res, count_keys=count_keys)
        return _ActionExecutionResult(
            action_ok=action_ok,
            partial_progress=partial_progress,
            outcome_note=self._format_gather_outcome(
                gather_res, action, block, upward_staircase=is_upward_staircase
            ),
            last_res=gather_res,
        )

    async def _handle_action_craft(self, ctx: _ActionContext) -> _ActionExecutionResult:
        raw_item = _strip_mc_namespace(ctx.decision.item_name)
        if not _ITEM_NAME_RE.fullmatch(raw_item):
            log.warning("event=mc_brain_craft_rejected item=%r", raw_item)
            return _ActionExecutionResult(outcome_note="craft:invalid_item")
        if self._is_sheltered(ctx.snap) and self._is_bed_item(raw_item):
            log.info("event=mc_brain_craft_blocked_in_shelter item=%s", raw_item)
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note=f"craft:blocked_in_shelter:{raw_item}"[:80],
                shelter_guarded=True,
            )
        craft_count = max(1, min(16, ctx.decision.count if ctx.decision.count > 0 else 1))
        craft_res = await self._dispatch_goal_result(
            {"action_type": "craft", "item_name": raw_item, "count": craft_count}
        )
        action_ok = self._receipt_ok(craft_res)
        waypoints_dirty = self._record_station_pos_from_res(
            craft_res, ctx.cur_dim, default_wp_name="workbench", action_ok=action_ok
        )
        return _ActionExecutionResult(
            action_ok=action_ok,
            outcome_note=self._format_craft_outcome(craft_res, raw_item),
            last_res=craft_res,
            waypoints_dirty=waypoints_dirty,
        )

    async def _handle_action_acquire(self, ctx: _ActionContext) -> _ActionExecutionResult:
        raw_item = _strip_mc_namespace(ctx.decision.item_name)
        if not _ITEM_NAME_RE.fullmatch(raw_item):
            log.warning("event=mc_brain_acquire_rejected item=%r", raw_item)
            return _ActionExecutionResult(outcome_note="acquire:invalid_item")
        if self._is_sheltered(ctx.snap) and not self._can_acquire_in_shelter(ctx.snap, raw_item):
            log.info(
                "event=mc_brain_acquire_blocked_in_shelter item=%s tod=%s",
                raw_item,
                getattr(ctx.snap, "time_of_day", ""),
            )
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note=f"acquire:blocked_in_shelter:{raw_item}"[:80],
                shelter_guarded=True,
            )
        acq_count = max(1, min(16, ctx.decision.count if ctx.decision.count > 0 else 1))
        acq_res = await self._dispatch_goal_result(
            {"action_type": "acquire", "item_name": raw_item, "count": acq_count}
        )
        action_ok = self._receipt_ok(acq_res)
        partial_progress = self._has_partial_progress(
            acq_res, count_keys=("acquired_count",), require_steps=True
        )
        waypoints_dirty = self._record_station_pos_from_res(
            acq_res, ctx.cur_dim, action_ok=(action_ok or partial_progress)
        )
        return _ActionExecutionResult(
            action_ok=action_ok,
            partial_progress=partial_progress,
            outcome_note=self._format_acquire_outcome(acq_res, raw_item),
            last_res=acq_res,
            waypoints_dirty=waypoints_dirty,
        )

    async def _handle_action_smelt(self, ctx: _ActionContext) -> _ActionExecutionResult:
        smelt_mode = ctx.decision.mode if ctx.decision.mode in _SMELT_MODES else "smelt"
        raw_item = _strip_mc_namespace(ctx.decision.item_name)
        if smelt_mode == "smelt":
            if not _ITEM_NAME_RE.fullmatch(raw_item):
                log.warning("event=mc_brain_smelt_rejected item=%r", raw_item)
                return _ActionExecutionResult(outcome_note="smelt:invalid_item")
        elif raw_item and not _ITEM_NAME_RE.fullmatch(raw_item):
            log.warning("event=mc_brain_smelt_rejected item=%r", raw_item)
            return _ActionExecutionResult(outcome_note="smelt:invalid_item")
        raw_fuel = _strip_mc_namespace(ctx.decision.fuel_name)
        if raw_fuel and not _ITEM_NAME_RE.fullmatch(raw_fuel):
            log.warning("event=mc_brain_smelt_rejected fuel=%r", raw_fuel)
            return _ActionExecutionResult(outcome_note="smelt:invalid_fuel")

        smelt_count = max(1, min(16, ctx.decision.count if ctx.decision.count > 0 else 1))
        params: dict[str, Any] = {"action_type": "smelt"}
        if smelt_mode != "smelt":
            params["mode"] = smelt_mode
        if raw_item:
            params["item_name"] = raw_item
        if smelt_mode == "smelt" or ctx.decision.count > 0:
            params["count"] = smelt_count
        if raw_fuel:
            params["fuel_name"] = raw_fuel
        smelt_res = await self._dispatch_goal_result(params)
        action_ok = self._receipt_ok(smelt_res)
        partial_progress = self._has_partial_progress(
            smelt_res, count_keys=("smelted_count",), allow_furnace_remaining=True
        )
        waypoints_dirty = self._record_station_pos_from_res(
            smelt_res,
            ctx.cur_dim,
            default_wp_name="furnace",
            action_ok=(action_ok or partial_progress),
        )
        return _ActionExecutionResult(
            action_ok=action_ok,
            partial_progress=partial_progress,
            outcome_note=self._format_smelt_outcome(smelt_res, raw_item, mode=smelt_mode),
            last_res=smelt_res,
            waypoints_dirty=waypoints_dirty,
        )

    async def _handle_action_hunt(self, ctx: _ActionContext) -> _ActionExecutionResult:
        raw_mob = _strip_mc_namespace(ctx.decision.target_mob.strip().lower())
        if raw_mob and raw_mob not in _HUNTABLE_MOBS:
            log.warning("event=mc_brain_hunt_rejected mob=%r", raw_mob)
            return _ActionExecutionResult(outcome_note=f"hunt:invalid_mob:{raw_mob[:24]}")
        hunt_params: dict[str, Any] = {
            "action_type": "hunt",
            "count": max(1, min(5, ctx.decision.count if ctx.decision.count > 0 else 1)),
        }
        if raw_mob:
            hunt_params["target_mob"] = raw_mob
        hunt_res = await self._dispatch_goal_result(hunt_params)
        action_ok = self._receipt_ok(hunt_res)
        partial_progress = self._has_partial_progress(hunt_res, count_keys=("hunted_count",))
        return _ActionExecutionResult(
            action_ok=action_ok,
            partial_progress=partial_progress,
            outcome_note=self._format_hunt_outcome(hunt_res, raw_mob),
            last_res=hunt_res,
        )

    async def _handle_action_attack(self, ctx: _ActionContext) -> _ActionExecutionResult:
        raw_mob = _strip_mc_namespace(ctx.decision.target_mob.strip().lower())
        if raw_mob and raw_mob not in _ATTACKABLE_HOSTILE_MOBS:
            log.warning("event=mc_brain_attack_rejected mob=%r", raw_mob)
            return _ActionExecutionResult(outcome_note=f"attack:invalid_mob:{raw_mob[:24]}")
        attack_params: dict[str, Any] = {
            "action_type": "attack",
            "count": max(1, min(5, ctx.decision.count if ctx.decision.count > 0 else 1)),
        }
        if raw_mob:
            attack_params["target_mob"] = raw_mob
        attack_res = await self._dispatch_goal_result(attack_params)
        action_ok = self._receipt_ok(attack_res)
        partial_progress = self._has_partial_progress(
            attack_res, count_keys=("killed_count", "attacked_count")
        )
        return _ActionExecutionResult(
            action_ok=action_ok,
            partial_progress=partial_progress,
            outcome_note=self._format_attack_outcome(attack_res, raw_mob),
            last_res=attack_res,
        )

    async def _handle_action_farm(self, ctx: _ActionContext) -> _ActionExecutionResult:
        farm_mode = ctx.decision.mode if ctx.decision.mode in _FARM_MODES else "auto"
        raw_crop = _strip_mc_namespace(
            (ctx.decision.item_name.strip() or ctx.decision.block_type.strip()).lower()
        )
        if raw_crop and not _ITEM_NAME_RE.fullmatch(raw_crop):
            log.warning("event=mc_brain_farm_rejected crop=%r", raw_crop)
            return _ActionExecutionResult(outcome_note="farm:invalid_crop")
        farm_params: dict[str, Any] = {
            "action_type": "farm",
            "mode": farm_mode,
            "count": max(1, min(16, ctx.decision.count if ctx.decision.count > 0 else 8)),
        }
        if raw_crop:
            farm_params["crop"] = raw_crop
        farm_res = await self._dispatch_goal_result(farm_params)
        action_ok = self._receipt_ok(farm_res)
        partial_progress = self._has_partial_progress(
            farm_res, count_keys=("harvested_count", "planted_count")
        )
        waypoints_dirty = False
        if (
            (action_ok or partial_progress)
            and isinstance(farm_res, dict)
            and farm_res.get("farm_pos") is not None
        ):
            waypoints_dirty = self.record_waypoint(
                "farm", farm_res.get("farm_pos"), dimension=ctx.cur_dim
            )
        return _ActionExecutionResult(
            action_ok=action_ok,
            partial_progress=partial_progress,
            outcome_note=self._format_farm_outcome(farm_res, farm_mode),
            last_res=farm_res,
            waypoints_dirty=waypoints_dirty,
        )

    def _evict_reclaimed_waypoint(
        self,
        *,
        mode: str,
        raw_item: str,
        res: dict[str, Any] | None,
        snap: Any,
        cur_dim: str,
    ) -> bool:
        if not isinstance(res, dict):
            return False
        ref_pos = self._coerce_waypoint_pos(
            res.get("station_pos") or res.get("bed_pos") or res.get("pos")
        )
        cur_pos = self._extract_pos_tuple(getattr(snap, "pos", None))
        anchor = (
            (float(ref_pos[0]), float(ref_pos[1]), float(ref_pos[2]))
            if ref_pos is not None
            else cur_pos
        )
        dim_prefix = (
            "nether_" if cur_dim == "the_nether" else "end_" if cur_dim == "the_end" else ""
        )
        if mode == "reclaim_bed":
            candidates = (f"{dim_prefix}camp_bed", f"{dim_prefix}home", "camp_bed", "home")
        else:
            st_type = _strip_mc_namespace(str(res.get("station_type") or raw_item or "").lower())
            mapped = _PLACE_WAYPOINT_MAP.get(st_type, "")
            if mapped == "chest":
                candidates = tuple(
                    k for k in self._waypoints if k == "chest" or k.startswith("chest_")
                )
            elif mapped:
                candidates = (f"{dim_prefix}{mapped}", mapped) if dim_prefix else (mapped,)
            else:
                candidates = (
                    (f"{dim_prefix}workbench", f"{dim_prefix}furnace", "workbench", "furnace")
                    if dim_prefix
                    else ("workbench", "furnace")
                )

        best_key = ""
        best_dist = float("inf")
        for key in candidates:
            entry = self._waypoints.get(key)
            if not isinstance(entry, dict):
                continue
            edim = normalize_dimension(entry.get("dimension")) or "overworld"
            if edim != cur_dim:
                continue
            epos = self._extract_pos_tuple(entry.get("pos"))
            if anchor is not None and epos is not None:
                dist = math.dist(anchor, epos)
                if dist <= 12.0 and dist < best_dist:
                    best_dist = dist
                    best_key = key
            elif not best_key:
                best_key = key
        if not best_key:
            return False
        self._waypoints.pop(best_key, None)
        self._camp.chest_contents.pop(best_key, None)
        return True

    async def _handle_action_interact(self, ctx: _ActionContext) -> _ActionExecutionResult:
        interact_mode = ctx.decision.mode.strip().lower()
        if interact_mode not in _INTERACT_MODES:
            log.warning("event=mc_brain_interact_rejected mode=%r", interact_mode)
            return _ActionExecutionResult(outcome_note="interact:invalid_mode")
        params: dict[str, Any] = {"action_type": "interact", "mode": interact_mode}
        raw_item = _strip_mc_namespace(ctx.decision.item_name.strip().lower())
        if raw_item:
            if not _ITEM_NAME_RE.fullmatch(raw_item):
                log.warning("event=mc_brain_interact_rejected item=%r", raw_item)
                return _ActionExecutionResult(outcome_note="interact:invalid_item")
            if interact_mode == "reclaim_station":
                params["station_type"] = raw_item
            else:
                params["item_name"] = raw_item
        if any(v != 0.0 for v in (ctx.decision.x, ctx.decision.y, ctx.decision.z)):
            if (
                abs(ctx.decision.x) <= 30_000_000
                and abs(ctx.decision.z) <= 30_000_000
                and -2048 <= ctx.decision.y <= 2048
            ):
                params["x"] = float(ctx.decision.x)
                params["y"] = float(ctx.decision.y)
                params["z"] = float(ctx.decision.z)
        interact_res = await self._dispatch_goal_result(params)
        action_ok = self._receipt_ok(interact_res)
        waypoints_dirty = False
        if action_ok and interact_mode in ("reclaim_bed", "reclaim_station"):
            if interact_mode == "reclaim_station":
                self._camp.recent_temp_station = ""
            waypoints_dirty = self._evict_reclaimed_waypoint(
                mode=interact_mode,
                raw_item=raw_item,
                res=interact_res,
                snap=ctx.snap,
                cur_dim=ctx.cur_dim,
            )
        return _ActionExecutionResult(
            action_ok=action_ok,
            outcome_note=self._format_interact_outcome(interact_res, interact_mode),
            last_res=interact_res,
            waypoints_dirty=waypoints_dirty,
        )

    async def _handle_action_sleep(self, ctx: _ActionContext) -> _ActionExecutionResult:
        if ctx.cur_dim != "overworld":
            log.warning("event=mc_brain_sleep_blocked_dimension dim=%s", ctx.cur_dim)
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note="sleep:bed_explodes_in_dimension",
            )
        if self._is_sheltered(ctx.snap):
            log.info("event=mc_brain_sleep_blocked_in_shelter")
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note="sleep:in_shelter_too_cramped",
                shelter_guarded=True,
            )
        sleep_res = await self._dispatch_goal_result({"action_type": "sleep"})
        action_ok = self._receipt_ok(sleep_res)
        waypoints_dirty = False
        placed_bed = isinstance(sleep_res, dict) and sleep_res.get("placed_bed") is True
        bed_reclaimed = isinstance(sleep_res, dict) and sleep_res.get("bed_reclaimed") is True
        if (
            isinstance(sleep_res, dict)
            and sleep_res.get("bed_pos") is not None
            and (action_ok or (placed_bed and not bed_reclaimed))
        ):
            _, waypoints_dirty = self.record_bed_waypoint(
                sleep_res.get("bed_pos"), dimension=ctx.cur_dim
            )
        return _ActionExecutionResult(
            action_ok=action_ok,
            outcome_note=self._format_sleep_outcome(sleep_res),
            last_res=sleep_res,
            waypoints_dirty=waypoints_dirty,
        )

    async def _handle_action_chest(self, ctx: _ActionContext) -> _ActionExecutionResult:
        chest_mode = (
            ctx.decision.mode
            if ctx.decision.mode in ("deposit", "withdraw", "inspect")
            else "deposit"
        )
        raw_item = _strip_mc_namespace(ctx.decision.item_name)
        if raw_item and not _ITEM_NAME_RE.fullmatch(raw_item):
            log.warning("event=mc_brain_chest_rejected item=%r", raw_item)
            return _ActionExecutionResult(outcome_note="chest:invalid_item")
        chest_params: dict[str, Any] = {
            "action_type": "chest",
            "mode": chest_mode,
            "count": max(1, min(64, ctx.decision.count if ctx.decision.count > 0 else 16)),
        }
        if raw_item:
            chest_params["item_name"] = raw_item
        chest_res = await self._dispatch_goal_result(chest_params)
        waypoints_dirty = False
        if isinstance(chest_res, dict) and chest_res.get("chest_pos") is not None:
            raw_items = chest_res.get("chest_summary")
            items_list = raw_items if isinstance(raw_items, list) else None
            _, waypoints_dirty = self.record_chest_waypoint(
                chest_res.get("chest_pos"),
                dimension=ctx.cur_dim,
                items=items_list,
            )
        action_ok = self._receipt_ok(chest_res)
        if action_ok and chest_mode == "deposit":
            self._no_junk_cooldown_until = -1e9
        return _ActionExecutionResult(
            action_ok=action_ok,
            outcome_note=self._format_chest_outcome(chest_res, chest_mode, raw_item),
            last_res=chest_res,
            waypoints_dirty=waypoints_dirty,
        )

    async def _handle_action_drop_junk(self, ctx: _ActionContext) -> _ActionExecutionResult:
        if self._is_sheltered(ctx.snap):
            log.info("event=mc_brain_drop_junk_blocked_in_shelter")
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note="drop_junk:in_shelter",
                shelter_guarded=True,
            )
        now = self._now()
        self._last_drop_junk_at = now
        self._drop_junk_cooldown_until = now + max(
            0.0, float(self.config.drop_junk_cooldown_seconds)
        )
        drop_params: dict[str, Any] = {"action_type": "drop_junk"}
        if ctx.decision.count > 0:
            drop_params["max_stacks"] = max(1, min(12, ctx.decision.count))
        drop_res = await self._dispatch_goal_result(drop_params)
        action_ok = self._receipt_ok(drop_res)
        if action_ok:
            self._no_junk_cooldown_until = -1e9
        elif isinstance(drop_res, dict):
            res_reason = str(drop_res.get("reason") or "").strip().lower()
            if res_reason == "no_junk_to_drop":
                self._drop_junk_cooldown_until = now + max(
                    float(self.config.drop_junk_cooldown_seconds),
                    float(self.config.drop_junk_no_junk_cooldown_seconds),
                )
                self._no_junk_cooldown_until = self._drop_junk_cooldown_until
        return _ActionExecutionResult(
            action_ok=action_ok,
            outcome_note=self._format_drop_junk_outcome(drop_res),
            last_res=drop_res,
        )

    async def _handle_action_place(self, ctx: _ActionContext) -> _ActionExecutionResult:
        raw_item = _strip_mc_namespace(ctx.decision.item_name)
        if not _ITEM_NAME_RE.fullmatch(raw_item):
            log.warning("event=mc_brain_place_rejected item=%r", raw_item)
            return _ActionExecutionResult(outcome_note="place:invalid_item")
        place_params: dict[str, Any] = {"action_type": "place", "item_name": raw_item}
        if any(v != 0.0 for v in (ctx.decision.x, ctx.decision.y, ctx.decision.z)):
            if (
                abs(ctx.decision.x) <= 30_000_000
                and abs(ctx.decision.z) <= 30_000_000
                and -2048 <= ctx.decision.y <= 2048
            ):
                place_params["x"] = float(ctx.decision.x)
                place_params["y"] = float(ctx.decision.y)
                place_params["z"] = float(ctx.decision.z)
        place_res = await self._dispatch_goal_result(place_params)
        action_ok = self._receipt_ok(place_res)
        waypoints_dirty = False
        if action_ok and isinstance(place_res, dict) and place_res.get("placed_pos") is not None:
            placed_pos = place_res.get("placed_pos")
            if self._is_bed_item(raw_item):
                _, waypoints_dirty = self.record_bed_waypoint(placed_pos, dimension=ctx.cur_dim)
            elif raw_item in ("chest", "barrel"):
                _, waypoints_dirty = self.record_chest_waypoint(placed_pos, dimension=ctx.cur_dim)
            else:
                wp_name = _PLACE_WAYPOINT_MAP.get(raw_item, "")
                if wp_name in ("workbench", "furnace"):
                    waypoints_dirty, is_temp = self.record_station_waypoint(
                        wp_name, placed_pos, dimension=ctx.cur_dim, explicit_place=True
                    )
                    if is_temp:
                        self._camp.recent_temp_station = raw_item
                elif wp_name and self.record_waypoint(wp_name, placed_pos, dimension=ctx.cur_dim):
                    waypoints_dirty = True
        return _ActionExecutionResult(
            action_ok=action_ok,
            outcome_note=self._format_place_outcome(place_res, raw_item),
            last_res=place_res,
            waypoints_dirty=waypoints_dirty,
        )

    async def _handle_action_give(self, ctx: _ActionContext) -> _ActionExecutionResult:
        candidate = ctx.decision.target_player.strip() or ctx.speaking_player.strip()
        raw_item = _strip_mc_namespace(ctx.decision.item_name)
        if not (_PLAYER_NAME_RE.fullmatch(candidate) and _ITEM_NAME_RE.fullmatch(raw_item)):
            log.warning("event=mc_brain_give_rejected target=%r item=%r", candidate, raw_item)
            return _ActionExecutionResult(outcome_note="give:invalid_args")
        give_count = max(1, min(64, ctx.decision.count if ctx.decision.count > 0 else 1))
        give_res = await self._dispatch_goal_result(
            {
                "action_type": "give",
                "target_player": candidate,
                "item_name": raw_item,
                "count": give_count,
            }
        )
        return _ActionExecutionResult(
            action_ok=self._receipt_ok(give_res),
            outcome_note=self._format_give_outcome(give_res, candidate, raw_item),
            last_res=give_res,
        )

    async def _handle_action_shelter(self, ctx: _ActionContext) -> _ActionExecutionResult:
        shelter_mode = (
            ctx.decision.mode if ctx.decision.mode in ("auto", "enter", "exit") else "auto"
        )
        shelter_res = await self._dispatch_goal_result(
            {"action_type": "shelter", "mode": shelter_mode}
        )
        return _ActionExecutionResult(
            action_ok=self._receipt_ok(shelter_res),
            outcome_note=self._format_shelter_outcome(shelter_res, shelter_mode),
            last_res=shelter_res,
        )

    async def _handle_action_guard(self, ctx: _ActionContext) -> _ActionExecutionResult:
        candidate = ctx.decision.target_player.strip() or ctx.speaking_player.strip()
        guard_params: dict[str, Any] = {"action_type": "guard"}
        if _PLAYER_NAME_RE.fullmatch(candidate):
            guard_params["target_player"] = candidate
        res = await self._dispatch_goal_result(guard_params)
        return _ActionExecutionResult(action_ok=self._receipt_ok(res), last_res=res)

    async def _handle_action_evade(self, ctx: _ActionContext) -> _ActionExecutionResult:
        prev_action = self.recent_turns[-1].get("action") if self.recent_turns else ""
        res = await self._dispatch_goal_result({"action_type": "evade"})
        action_ok = self._receipt_ok(res)
        outcome_note = ""
        if isinstance(res, dict):
            already = bool(res.get("already_evading")) or (
                getattr(ctx.snap, "combat_mode", "") == "evade"
            )
            fled = bool(res.get("fled_to"))
            if fled:
                outcome_note = "evade:fled"
            elif already and prev_action == "evade":
                outcome_note = "evade:already_active_try_shelter_or_gather"
            elif already:
                outcome_note = "evade:already_active_no_threat"
            else:
                outcome_note = "evade:active"
        return _ActionExecutionResult(action_ok=action_ok, outcome_note=outcome_note, last_res=res)

    async def _handle_action_goto(self, ctx: _ActionContext) -> _ActionExecutionResult:
        return await _GOTO_RELAY_HANDLER.execute(self, ctx)

    async def _handle_action_simple_goal(self, ctx: _ActionContext) -> _ActionExecutionResult:
        action = ctx.decision.action
        res = await self._dispatch_goal_result({"action_type": action})
        action_ok = self._receipt_ok(res)
        partial_progress = False
        outcome_note = ""
        if action == "explore" and isinstance(res, dict):
            raw_moved = res.get("moved_blocks")
            has_moved = isinstance(raw_moved, int) and not isinstance(raw_moved, bool)
            if action_ok and has_moved:
                outcome_note = f"explored:{raw_moved}m"
            elif (not action_ok) and res.get("partial") is True and has_moved and raw_moved >= 8:
                partial_progress = True
                outcome_note = f"explored:{raw_moved}m(partial)"
            elif not action_ok and res.get("reason"):
                outcome_note = f"explore:{str(res['reason'])[:32]}"
        elif action == "look_signs" and action_ok and isinstance(res, dict):
            raw_signs = res.get("signs")
            if isinstance(raw_signs, list) and raw_signs:
                safe_signs = [
                    _sanitize_text(str(s), max_tokens=10)[:28]
                    for s in raw_signs[:2]
                    if str(s or "").strip()
                ]
                if safe_signs:
                    outcome_note = f"signs:{';'.join(safe_signs)}"[:80]
            if not outcome_note and res.get("summary"):
                outcome_note = f"signs:{_sanitize_text(str(res['summary']), max_tokens=20)}"[:80]
        elif action == "observe" and action_ok and isinstance(res, dict):
            raw_rares = res.get("rare_blocks")
            if isinstance(raw_rares, list) and raw_rares:
                safe_rares: list[str] = []
                for r in raw_rares[:4]:
                    if isinstance(r, dict):
                        blk = _strip_mc_namespace(str(r.get("block") or "").strip().lower())
                        if not _ITEM_NAME_RE.fullmatch(blk):
                            continue
                        rpos = self._coerce_waypoint_pos(r.get("pos"))
                        if rpos is not None:
                            safe_rares.append(f"{blk}@({rpos[0]},{rpos[1]},{rpos[2]})")
                        else:
                            safe_rares.append(blk)
                    elif isinstance(r, str) and r.strip():
                        clean_r = _sanitize_text(r.strip(), max_tokens=8)[:24]
                        if clean_r:
                            safe_rares.append(clean_r)
                if safe_rares:
                    outcome_note = f"observed:rares={','.join(safe_rares)}"[:80]
            if not outcome_note and res.get("summary"):
                outcome_note = f"observed:{_sanitize_text(str(res['summary']), max_tokens=20)}"[:80]
        elif not action_ok and isinstance(res, dict) and res.get("reason"):
            outcome_note = f"{action}:{str(res['reason'])[:32]}"
        return _ActionExecutionResult(
            action_ok=action_ok,
            partial_progress=partial_progress,
            outcome_note=outcome_note,
            last_res=res,
        )

    def _update_plan_after_action(
        self,
        *,
        decision: McBrainDecision,
        action: str,
        exec_res: _ActionExecutionResult,
        is_threat_interrupt: bool,
    ) -> None:
        if action not in ("goto", "none", "observe") and not is_threat_interrupt:
            self._goto_relay = None

        clean_next_goal = _sanitize_text(decision.next_goal, max_tokens=25)[:60]
        if clean_next_goal:
            self._active_plan = clean_next_goal
        elif (
            action == "goto"
            and (exec_res.action_ok or exec_res.partial_progress)
            and isinstance(self._goto_relay, dict)
            and self._goto_relay.get("auto_plan")
        ):
            self._active_plan = str(self._goto_relay["auto_plan"])[:60]
        elif (
            exec_res.relay_terminated
            or (action == "goto" and exec_res.action_ok and self._goto_relay is None)
        ) and self._active_plan.startswith(_GOTO_RELAY_PLAN_PREFIX):
            self._active_plan = ""
        elif not (action == "goto" and (is_threat_interrupt or self._goto_relay is not None)):
            self._active_plan = ""

    async def _update_post_action_state(
        self,
        *,
        action: str,
        exec_res: _ActionExecutionResult,
        is_threat_interrupt: bool,
        is_shelter_blocked: bool,
        is_still_in_water: bool,
        snap: Any = None,
    ) -> str:
        outcome_note = exec_res.outcome_note
        last_res = exec_res.last_res
        res_reason_norm = (
            str(last_res.get("reason") or "").strip().lower() if isinstance(last_res, dict) else ""
        )
        is_partial_continue = exec_res.partial_progress and (
            action == "goto" or res_reason_norm in _PARTIAL_PROGRESS_REASONS
        )
        fled = isinstance(last_res, dict) and bool(last_res.get("fled_to"))
        threats_flag = isinstance(last_res, dict) and last_res.get("threats_nearby") is True
        already_evading = action == "evade" and (
            (isinstance(last_res, dict) and bool(last_res.get("already_evading")))
            or outcome_note
            in (
                "evade:already_active_no_threat",
                "evade:already_active_try_shelter_or_gather",
            )
        )
        is_noop_evade = (
            action == "evade"
            and exec_res.action_ok
            and already_evading
            and not fled
            and not threats_flag
        )
        if is_noop_evade:
            now = self._now()
            self._failures.clear_streak()
            self._threat_interrupt_pending = False
            self._last_threat_mob = ""
            self._evade_noop_streak += 1
            if self._evade_noop_streak == 1:
                self._prune_recent_failures(now)
                prev_cnt, _ = self._recent_failure_counts.get("evade:noop_stall", (0, 0.0))
                self._recent_failure_counts["evade:noop_stall"] = (prev_cnt + 1, now)
            else:
                self._record_action_failure("evade", "evade:noop_stall", now)
        elif exec_res.action_ok or exec_res.partial_progress:
            self._failures.clear_streak()
            self._clear_failures_for_action(action)
            if action != "evade":
                self._clear_failures_for_action("evade")
            self._evade_noop_streak = 0
            self._threat_interrupt_pending = False
            self._last_threat_mob = ""
        elif is_threat_interrupt:
            # Survival interruption: re-evaluate threat/evade promptly without failure backoff.
            self._evade_noop_streak = 0
            self._threat_interrupt_pending = True
            if action in ("goto", "explore"):
                check_snap = snap if snap is not None else self.plugin.snapshot
                if self._is_underground_overworld(check_snap) or self._is_underground_overworld(
                    self.plugin.snapshot
                ):
                    self._record_underground_nav_interrupt(
                        action, res_reason_norm or "interrupted_by_threat", self._now()
                    )
            raw_tm = (
                _strip_mc_namespace(str(last_res.get("threat_mob") or "").strip().lower())
                if isinstance(last_res, dict)
                else ""
            )
            self._last_threat_mob = raw_tm if _ITEM_NAME_RE.fullmatch(raw_tm) else ""
            if self._last_threat_mob and outcome_note and self._last_threat_mob not in outcome_note:
                outcome_note = f"{outcome_note}({self._last_threat_mob})"[:80]
            latest_snap = self.plugin.snapshot
            if getattr(latest_snap, "combat_mode", "evade") == "guard" and (
                self._has_creeper_or_critical_hp(latest_snap)
            ):
                await self._dispatch_goal_safe({"action_type": "evade"})
        elif is_shelter_blocked:
            self._evade_noop_streak = 0
            self._threat_interrupt_pending = False
            self._last_threat_mob = ""
        elif action not in ("none", "idle", "stay", "observe"):
            self._evade_noop_streak = 0
            self._consecutive_failures += 1
            self._record_action_failure(action, outcome_note, self._now())
            self._threat_interrupt_pending = False
            self._last_threat_mob = ""
        else:
            self._evade_noop_streak = 0

        live_snap = self.plugin.snapshot if self.plugin.snapshot is not None else snap
        night_exposed_or_phantom = (
            self._is_night_time(live_snap)
            and not self._is_sheltered(live_snap)
            and getattr(live_snap, "sky_exposed", None) is not False
        ) or self._has_phantom_threat(live_snap)
        raw_live_hp = getattr(live_snap, "health", None)
        low_live_hp = (
            isinstance(raw_live_hp, (int, float))
            and not isinstance(raw_live_hp, bool)
            and float(raw_live_hp) <= 10.0
        )

        if action == "explore" and (exec_res.action_ok or exec_res.partial_progress):
            self._nav.consecutive_explore_count += 1
        elif action not in ("explore", "observe", "look_signs", "none", "idle") and (
            exec_res.action_ok or exec_res.partial_progress
        ):
            self._nav.consecutive_explore_count = 0

        if action in ("goto", "explore", "sleep", "shelter") and exec_res.action_ok:
            self._camp.recent_temp_station = ""

        if action == "shelter":
            if exec_res.action_ok:
                self._shelter.urgent_shelter_retry_pending = False
                self._shelter.last_shelter_fail_reason = ""
            elif res_reason_norm == "unsafe_shelter_ground":
                self._shelter.last_shelter_fail_reason = "unsafe_shelter_ground"
                if night_exposed_or_phantom or low_live_hp:
                    self._shelter.urgent_shelter_retry_pending = True
        elif action == "sleep" and exec_res.action_ok:
            self._shelter.urgent_shelter_retry_pending = False
            self._shelter.last_shelter_fail_reason = ""
        elif self._is_sheltered(live_snap) or not night_exposed_or_phantom:
            self._shelter.urgent_shelter_retry_pending = False
            if action != "shelter":
                self._shelter.last_shelter_fail_reason = ""

        if is_noop_evade and (night_exposed_or_phantom or low_live_hp):
            self._shelter.urgent_shelter_retry_pending = True

        if is_threat_interrupt:
            self._evade_backoff_active = False
        elif action == "evade":
            if not exec_res.action_ok or is_noop_evade:
                self._evade_backoff_active = False
            else:
                self._evade_backoff_active = bool(fled or threats_flag or not already_evading)
        else:
            self._evade_backoff_active = False
        self._chain_next_step = bool(
            (exec_res.action_ok or is_partial_continue)
            and action in _CHAINABLE_ACTIONS
            and (bool(self._active_plan) or is_partial_continue)
        )
        if is_threat_interrupt:
            self._recovery_retry_pending = True
        elif self._shelter.urgent_shelter_retry_pending:
            self._recovery_retry_pending = True
        elif is_noop_evade and self._evade_noop_streak >= 2:
            self._recovery_retry_pending = True
        elif is_shelter_blocked or exec_res.relay_terminated or is_partial_continue:
            self._recovery_retry_pending = False
        elif is_still_in_water:
            self._recovery_retry_pending = self._consecutive_failures <= 3
        else:
            self._recovery_retry_pending = bool(
                (not exec_res.action_ok)
                and action
                in ((_CHAINABLE_ACTIONS - {"drop_junk"}) | {"explore", "goto", "shelter"})
                and self._consecutive_failures <= 2
            )
        return outcome_note

    async def _apply_decision(
        self,
        decision: McBrainDecision,
        *,
        snap: Any,
        speaking_player: str,
        trigger: str,
        input_summary: str,
        chat_batch: list[tuple[str, str]] | None = None,
        event_batch: list[dict[str, Any]] | None = None,
    ) -> None:
        now = self._now()
        clean_say = _sanitize_chat_say(decision.say, max_len=120)
        if clean_say:
            if trigger != "player_chat" and self._is_duplicate_recent_say(clean_say, now):
                log.info("event=mc_brain_duplicate_say_suppressed trigger=%s", trigger)
                clean_say = ""
            else:
                await self._dispatch_goal_safe({"action_type": "chat", "message": clean_say})
                self._record_outbound_say(clean_say, now)
                say_lower = clean_say.lower()
                for nearby_p in getattr(snap, "nearby_players", ()) or ():
                    p_str = str(nearby_p or "").strip()
                    if p_str and p_str.lower() in say_lower:
                        self._note_player_spotted(p_str, now)

        action = decision.action
        cur_dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        ctx = _ActionContext(
            decision=decision,
            snap=snap,
            speaking_player=speaking_player,
            cur_dim=cur_dim,
        )
        handler = ACTION_HANDLERS.get(action)
        exec_res = await handler(self, ctx) if handler is not None else _ActionExecutionResult()

        res_reason_norm = (
            str(exec_res.last_res.get("reason") or "").strip().lower()
            if isinstance(exec_res.last_res, dict)
            else ""
        )
        is_threat_interrupt = (not exec_res.action_ok) and _is_threat_interrupt_reason(
            res_reason_norm
        )
        is_shelter_blocked = exec_res.shelter_guarded or (
            (not exec_res.action_ok) and res_reason_norm in _SHELTER_BLOCKED_REASONS
        )
        is_still_in_water = (
            action == "explore" and (not exec_res.action_ok) and res_reason_norm == "still_in_water"
        )

        self._update_plan_after_action(
            decision=decision,
            action=action,
            exec_res=exec_res,
            is_threat_interrupt=is_threat_interrupt,
        )
        outcome_note = await self._update_post_action_state(
            action=action,
            exec_res=exec_res,
            is_threat_interrupt=is_threat_interrupt,
            is_shelter_blocked=is_shelter_blocked,
            is_still_in_water=is_still_in_water,
            snap=snap,
        )
        if exec_res.waypoints_dirty:
            await self._save_waypoints_safe()

        clean_reason = _sanitize_text(decision.reason, max_tokens=30)[:60]
        self._last_reason = clean_reason or action
        self._append_recent_turn(
            trigger=trigger,
            input_summary=input_summary,
            say=clean_say,
            action=action,
            reason=clean_reason,
            outcome=outcome_note,
        )
        self._record_last_turn_snapshot(self.plugin.snapshot, action)
        self._record_turn_recap(
            chat_batch=chat_batch,
            event_batch=event_batch,
            clean_say=clean_say,
            action=action,
            action_ok=exec_res.action_ok,
            outcome_note=outcome_note,
            last_res=exec_res.last_res,
        )
        await self.flush_progression_milestones()
        await self._push_status_safe()

    async def _run_local_fallback(
        self,
        chat_batch: list[tuple[str, str]],
        *,
        snap: Any,
        speaking_player: str,
        reason: str,
    ) -> None:
        combined = " ".join(msg for _, msg in chat_batch)
        clean_say = ""
        if any(kw in combined for kw in _LOCAL_STOP_KEYWORDS):
            await self._dispatch_goal_safe({"action_type": "stop"})
            clean_say = "好哒，我乖乖站在这里等你喵~"
            await self._dispatch_goal_safe({"action_type": "chat", "message": clean_say})
            self._last_reason = f"fallback_stop:{reason}"[:60]
        elif any(kw in combined for kw in _LOCAL_EVADE_KEYWORDS):
            await self._dispatch_goal_safe({"action_type": "evade"})
            self._evade_backoff_active = True
            self._chain_next_step = False
            self._recovery_retry_pending = False
            clean_say = "好哒，我先切到躲避模式注意安全喵~"
            await self._dispatch_goal_safe({"action_type": "chat", "message": clean_say})
            self._last_reason = f"fallback_evade:{reason}"[:60]
        elif any(kw in combined for kw in _LOCAL_GUARD_KEYWORDS):
            target = speaking_player.strip()
            if not _PLAYER_NAME_RE.fullmatch(target):
                nearby = getattr(snap, "nearby_players", ()) or ()
                target = next((p for p in nearby if _PLAYER_NAME_RE.fullmatch(str(p))), "")
            params: dict[str, Any] = {"action_type": "guard"}
            if _PLAYER_NAME_RE.fullmatch(target):
                params["target_player"] = target
            await self._dispatch_goal_safe(params)
            clean_say = "收到，猫猫切到护卫模式护着你喵~"
            await self._dispatch_goal_safe({"action_type": "chat", "message": clean_say})
            self._last_reason = f"fallback_guard:{reason}"[:60]
        elif any(kw in combined for kw in _LOCAL_FOLLOW_KEYWORDS):
            target = speaking_player.strip()
            if not _PLAYER_NAME_RE.fullmatch(target):
                nearby = getattr(snap, "nearby_players", ()) or ()
                target = next((p for p in nearby if _PLAYER_NAME_RE.fullmatch(str(p))), "")
            clean_say = "来啦来啦！这就跟上你喵~"
            await self._dispatch_goal_safe({"action_type": "chat", "message": clean_say})
            if _PLAYER_NAME_RE.fullmatch(target):
                await self._dispatch_goal_safe({"action_type": "follow", "target_player": target})
            self._last_reason = f"fallback_follow:{reason}"[:60]
        elif any(kw in combined for kw in _LOCAL_GREETING_KEYWORDS):
            clean_say = "在呢！猫猫看到你啦喵~"
            await self._dispatch_goal_safe({"action_type": "chat", "message": clean_say})
            self._last_reason = f"fallback_chat:{reason}"[:60]
        else:
            self._last_reason = f"fallback_noop:{reason}"[:60]
        if clean_say:
            self._record_outbound_say(clean_say, self._now())
        self._record_turn_recap(chat_batch=chat_batch, clean_say=clean_say)
        await self._push_status_safe()

    async def _push_status_safe(self, *, mark_idle: bool = True) -> None:
        if mark_idle:
            self._cycle_busy = False
        if not self.plugin.client.connected:
            return
        try:
            await self.plugin._push_client_status()
        except Exception:
            pass


ActionHandler = Callable[
    [_PlayBrainActionsMixin, _ActionContext], Awaitable[_ActionExecutionResult]
]

ACTION_HANDLERS: dict[str, ActionHandler] = {
    "stay": _PlayBrainActionsMixin._handle_action_stay,
    "follow": _PlayBrainActionsMixin._handle_action_follow,
    "gather": _PlayBrainActionsMixin._handle_action_gather_or_mine,
    "mine": _PlayBrainActionsMixin._handle_action_gather_or_mine,
    "craft": _PlayBrainActionsMixin._handle_action_craft,
    "acquire": _PlayBrainActionsMixin._handle_action_acquire,
    "smelt": _PlayBrainActionsMixin._handle_action_smelt,
    "hunt": _PlayBrainActionsMixin._handle_action_hunt,
    "attack": _PlayBrainActionsMixin._handle_action_attack,
    "farm": _PlayBrainActionsMixin._handle_action_farm,
    "interact": _PlayBrainActionsMixin._handle_action_interact,
    "sleep": _PlayBrainActionsMixin._handle_action_sleep,
    "chest": _PlayBrainActionsMixin._handle_action_chest,
    "drop_junk": _PlayBrainActionsMixin._handle_action_drop_junk,
    "place": _PlayBrainActionsMixin._handle_action_place,
    "give": _PlayBrainActionsMixin._handle_action_give,
    "shelter": _PlayBrainActionsMixin._handle_action_shelter,
    "guard": _PlayBrainActionsMixin._handle_action_guard,
    "evade": _PlayBrainActionsMixin._handle_action_evade,
    "goto": _PlayBrainActionsMixin._handle_action_goto,
    "explore": _PlayBrainActionsMixin._handle_action_simple_goal,
    "look_signs": _PlayBrainActionsMixin._handle_action_simple_goal,
    "observe": _PlayBrainActionsMixin._handle_action_simple_goal,
    "idle": _PlayBrainActionsMixin._handle_action_simple_goal,
}
_PlayBrainActionsMixin.ACTION_HANDLERS = ACTION_HANDLERS
