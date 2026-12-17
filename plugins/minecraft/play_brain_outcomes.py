"""Pure action outcome formatters and in-shelter crafting guards for `McPlayBrain`."""

from __future__ import annotations

import math
from typing import Any

from .play_brain_models import (
    _ITEM_NAME_RE,
    _PARTIAL_PROGRESS_REASONS,
    _sanitize_text,
)


class _PlayBrainOutcomesMixin:
    """Mixin providing partial-progress checks, outcome formatters, and shelter craft guards."""

    @staticmethod
    def _has_partial_progress(
        res: dict[str, Any] | None,
        *,
        count_keys: tuple[str, ...] = (),
        require_steps: bool = False,
        allow_furnace_remaining: bool = False,
    ) -> bool:
        if (
            not isinstance(res, dict)
            or res.get("outcome") in ("blocked", "interrupted")
            or res.get("interrupted")
        ):
            return False
        if res.get("outcome") == "progressed":
            return True
        if res.get("ok") is True and not res.get("partial"):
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


__all__ = ["_PlayBrainOutcomesMixin"]
