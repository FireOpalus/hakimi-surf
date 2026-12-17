"""Normalize mixed v2/v3 bridge replies before the controller or a caller sees them."""

from __future__ import annotations

import math
from typing import Any

from .play_brain_models import _is_threat_interrupt_reason


def _floor_y(pos: Any) -> int | None:
    if isinstance(pos, (tuple, list)) and len(pos) == 3:
        y = pos[1]
        if type(y) in (int, float) and -2048 <= y <= 2048:
            return math.floor(y)
    return None


def normalize_goal_receipt(
    params: dict[str, Any], result: dict[str, Any], before: Any
) -> dict[str, Any]:
    """Prefer interrupts to incidental gains. A staircase must actually change floors."""
    if not isinstance(result, dict) or not any(
        k in result for k in ("outcome", "ok", "partial", "interrupted")
    ):
        return result
    res = dict(result)
    state = res.get("outcome")
    reason = str(res.get("reason") or "")
    if (
        state == "interrupted"
        or res.get("interrupted") is True
        or reason == "mc_goal_cancelled"
        or _is_threat_interrupt_reason(reason)
    ):
        res.update(ok=False, interrupted=True, outcome="interrupted")
        return res

    action = params.get("action_type")
    if action == "mine" and params.get("mode") == "staircase":
        start = _floor_y(before)
        snapshot = res.get("snapshot")
        end = _floor_y(snapshot.get("pos") if isinstance(snapshot, dict) else res.get("pos"))
        if end is None and type(res.get("current_y")) is int:
            end = res["current_y"]
        # Legacy bridge replies can say "surface" while their own fresh
        # snapshot still shows a roof. Preserve omitted sky data for v2.
        if isinstance(snapshot, dict) and snapshot.get("sky_exposed") is False:
            res["reached_surface"] = False
        target = params.get("target_y")
        direction = res.get("direction")
        if start is not None and type(target) is int and target != start:
            direction = "up" if target > start else "down"
        if start is not None and end is not None and direction in ("up", "down"):
            advance = end - start if direction == "up" else start - end
            res["current_y"] = end
            reported = res.get("steps_completed")
            if type(reported) is int and reported > max(0, advance):
                res["steps_completed"] = max(0, advance)
            if (
                advance <= 0
                and res.get("reached_surface") is not True
                and (res.get("ok") or res.get("partial") or reported or state == "progressed")
            ):
                res.update(
                    ok=False,
                    partial=False,
                    steps_completed=0,
                    outcome="blocked",
                    reached_target_y=False,
                    summary=f"阶梯未能推进，当前 Y={end}",
                    reason="staircase_stalled",
                )
                return res
            if advance > 0 and type(target) is int and res.get("reached_surface") is not True:
                short = end < target if direction == "up" else end > target
                if short:
                    res["reached_target_y"] = False
                    if res.get("ok") or state == "progressed" or res.get("partial"):
                        res["partial"] = True
                        res["summary"] = f"阶梯已推进，当前 Y={end}，目标 Y={target}"
    if res.get("accepted", True) is not True or state not in (None, "completed", "progressed"):
        res.update(ok=False, partial=False, outcome="blocked")
    elif state == "progressed" or res.get("partial") is True:
        res.update(ok=False, partial=True, outcome="progressed")
        if not reason:
            res["reason"] = "goto_partial_progress" if action == "goto" else "partial_progress"
    elif res.get("ok") is True:
        res["outcome"] = "completed"
    else:
        res.update(ok=False, outcome="blocked")
    return res
