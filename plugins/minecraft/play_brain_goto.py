"""Segmented goto relay handler and coordinate helpers for `McPlayBrain`."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any

from .play_brain_models import (
    _GOTO_RELAY_PLAN_PREFIX,
    McBrainDecision,
    _is_threat_interrupt_reason,
    normalize_dimension,
)

log = logging.getLogger("hakimi_plugin_minecraft")


@dataclass(slots=True)
class _ActionContext:
    decision: McBrainDecision
    snap: Any
    speaking_player: str
    cur_dim: str
    chest_pos: tuple[float, float, float] | None = None
    player_command: bool = False
    cave_exit: bool = False
    survival_step: bool = False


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
        *,
        step_limit: float = 64.0,
    ) -> tuple[tuple[float, float, float], bool]:
        """Compute next safe goto waypoint using XZ-first progress, then Y convergence."""
        cx, cy, cz = cur_pos
        tx, ty, tz = target
        seg_len = min(step_limit, max(16.0, float(config.goto_segment_distance)))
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
                action_ok=False,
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
        if effective_ok:
            brain._goto_relay = relay
            return _ActionExecutionResult(
                action_ok=False,
                outcome_note="goto:no_movement_progress",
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

        survey = ctx.survival_step and brain._objective.phase == "survey"
        if survey:
            # A 12 s walk over a hill needs room for detours. Replan once
            # with a nearer landing if the first leg had no walkable path.
            task = brain._objective
            retry = task.failed_here(task.target, ctx.snap, brain.plugin.clock())
            waypoint, is_segmented = self.compute_waypoint(
                brain.config, cur_pos, target, step_limit=11.0 if retry else 22.0
            )
        else:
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
        if ctx.cave_exit or survey:
            goto_params.update(walk_only=True, timeout_ms=12000)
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
            and (
                goto_res.get("ok") is True
                or res_reason == "goto_partial_progress"
                or goto_res.get("outcome") == "progressed"
            )
            and not goto_res.get("interrupted")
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


class _PlayBrainGotoMixin:
    """Mixin providing coordinate extraction and goto relay helper methods."""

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


__all__ = [
    "GotoRelayHandler",
    "_ActionContext",
    "_ActionExecutionResult",
    "_GOTO_RELAY_HANDLER",
    "_PlayBrainGotoMixin",
]
