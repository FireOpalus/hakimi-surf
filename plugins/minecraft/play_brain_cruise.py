"""Layer 1 cruise/chat routing, state serialization, and fast survival helpers for `McPlayBrain`."""

from __future__ import annotations

import logging
import math
from typing import Any, Literal

from hakimi_plugin_sdk import PluginRpcError
from hakimi_plugin_sdk.protocol import ScreenDecisionResult, parse_screen_decision_result

from .play_brain_models import (
    _AERIAL_HOSTILE_MOBS,
    _ALL_SAFE_FOODS,
    _CHAT_DETAIL_HINTS,
    _COOKABLE_RAW_FOODS,
    _EVADE_FAST_MILESTONES,
    _FAST_SURVIVAL_MILESTONES,
    _MC_CHAT_INTENT_TEMPLATE,
    _MC_CRUISE_GATE_TEMPLATE,
    _PLAYER_NAME_RE,
    _READY_SAFE_FOODS,
    McBrainDecision,
    _is_creeper_guard_blocker,
    _is_immediate_hostile,
    _is_threat_interrupt_reason,
    _is_transient_ai_error,
    _parse_nearby_entity,
    _sanitize_text,
    normalize_dimension,
    normalize_item_alias,
)

log = logging.getLogger("hakimi_plugin_minecraft")

_UNDERGROUND_NAV_FAIL_TOKENS = (
    "interrupted",
    "path_stuck",
    "failed",
    "no_movement_progress",
    "relay_stalled",
    "blocked",
    "unreachable",
    "timeout",
    "stuck",
)


class _PlayBrainCruiseMixin:
    """Mixin providing Layer 1 gate screening, cruise scheduling, and state snapshots."""

    @staticmethod
    def _is_sheltered(snap: Any) -> bool:
        if bool(getattr(snap, "in_shelter", False)):
            return True
        reflex = getattr(snap, "reflex_modes", ()) or ()
        if "sheltered" in reflex:
            return True
        return str(getattr(snap, "activity", "") or "").strip() == "掩体避险"

    @staticmethod
    def _is_night_time(snap: Any) -> bool:
        dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        if dim != "overworld":
            return False
        tod = str(getattr(snap, "time_of_day", "") or "").strip().lower()
        return tod in ("night", "sunset", "dusk")

    def _has_active_goto_relay(self, snap: Any) -> bool:
        relay = self._goto_relay
        if not isinstance(relay, dict):
            return False
        cur_dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        rdim = normalize_dimension(relay.get("dimension")) or "overworld"
        return cur_dim == rdim and isinstance(relay.get("target"), tuple)

    def _compute_cruise_interval(self, snap: Any, now: float) -> float:
        has_players = bool(snap.nearby_players)
        base_interval = (
            self.config.cruise_interval_seconds
            if has_players
            else self.config.solo_cruise_interval_seconds
        )
        self._prune_calls(now)
        if self._first_cruise_pending:
            return min(
                base_interval,
                max(0.01, self.config.initial_cruise_delay_seconds),
            )
        reflex = set(getattr(snap, "reflex_modes", ()) or ())
        activity = str(getattr(snap, "activity", "") or "").strip()
        is_sheltered_hold = self._is_sheltered(snap) and self._is_night_time(snap)
        if is_sheltered_hold:
            return base_interval * max(1.0, float(self.config.sheltered_cruise_multiplier))
        if self._post_death_recovery_pending:
            return min(
                base_interval,
                max(0.01, float(self.config.post_death_recovery_interval_seconds)),
            )
        if (self._threat_interrupt_pending or self._shelter.urgent_shelter_retry_pending) and len(
            self._call_times
        ) < max(1, self.config.max_calls_per_10m - 1):
            return min(
                base_interval,
                max(0.01, float(self.config.threat_interrupt_interval_seconds)),
            )
        is_evade_hold = (
            self._evade_backoff_active
            or "evade_active" in reflex
            or activity in ("躲避怪物", "举盾躲避", "远离苦力怕", "远离威胁")
        )
        if is_evade_hold:
            return base_interval * max(1.0, float(self.config.evade_cruise_multiplier))
        if (
            self._has_active_goto_relay(snap)
            and isinstance(self._goto_relay, dict)
            and self._goto_relay.get("auto_continue")
            and "hazard_water" not in reflex
            and not self._is_sheltered(snap)
        ):
            return min(
                base_interval,
                max(0.01, float(self.config.goto_auto_continue_interval_seconds)),
            )
        failure_level = max(self._consecutive_failures, self._same_failure_streak)
        if failure_level >= 2 and not bool(getattr(snap, "in_water", False)):
            mult = 1.5 if failure_level == 2 else min(2.5, 1.5 + 0.5 * (failure_level - 2))
            cap = max(base_interval, float(self.config.max_failure_backoff_seconds))
            return min(base_interval * mult, cap)
        chained_interval = (
            self.config.chained_step_interval_seconds
            if has_players
            else self.config.solo_chained_step_interval_seconds
        )
        if self._chain_next_step and len(self._call_times) < max(
            1, self.config.max_calls_per_10m - 2
        ):
            return min(
                base_interval,
                max(0.01, chained_interval),
            )
        recovery_interval = (
            self.config.recovery_step_interval_seconds
            if has_players
            else self.config.solo_recovery_step_interval_seconds
        )
        if self._recovery_retry_pending and len(self._call_times) < max(
            1, self.config.max_calls_per_10m - 2
        ):
            return min(
                base_interval,
                max(0.01, recovery_interval),
            )
        return base_interval

    async def _check_budget_and_rate(self, now: float, *, trigger: str = "cruise") -> str | None:
        self._prune_calls(now)
        if trigger in ("player_chat", "milestone_event"):
            urgent_cap = (
                self.config.max_urgent_calls_per_10m
                if self.config.max_urgent_calls_per_10m is not None
                else self.config.max_calls_per_10m
            )
            if len(self._urgent_call_times) >= max(1, urgent_cap):
                return "rate_limited"
        elif len(self._call_times) >= max(1, self.config.max_calls_per_10m):
            return "rate_limited"
        try:
            budget = await self.plugin.client.ai_budget_check("proactive")
        except PluginRpcError as exc:
            return exc.code
        if isinstance(budget, dict) and (
            budget.get("hard_stop") or not budget.get("available", True)
        ):
            return "budget_exhausted"
        return None

    @staticmethod
    def _has_creeper_or_critical_hp(snap: Any) -> bool:
        hp = getattr(snap, "health", None)
        if isinstance(hp, (int, float)) and not isinstance(hp, bool) and hp <= 7:
            return True
        entities = getattr(snap, "nearby_entities", ()) or ()
        return any(_is_creeper_guard_blocker(_parse_nearby_entity(ent)) for ent in entities)

    @staticmethod
    def _inventory_count(snap: Any, item_id: str) -> int:
        inv = getattr(snap, "inventory_summary", ()) or ()
        target = normalize_item_alias(item_id.strip().lower())
        total = 0
        for entry in inv:
            if isinstance(entry, str) and ":" in entry:
                raw_id, raw_cnt = entry.split(":", 1)
                if normalize_item_alias(raw_id.strip().lower()) == target:
                    try:
                        total += int(raw_cnt)
                    except ValueError:
                        pass
        return total

    def _record_last_turn_snapshot(self, snap: Any, action: str) -> None:
        pos = getattr(snap, "pos", None)
        pos_tuple = (
            (float(pos[0]), float(pos[1]), float(pos[2]))
            if isinstance(pos, (list, tuple))
            and len(pos) == 3
            and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in pos)
            else None
        )
        self._last_turn_snapshot = {
            "ts": self._now(),
            "health": getattr(snap, "health", None),
            "food": getattr(snap, "food", None),
            "pos": pos_tuple,
            "action": action,
        }

    def _compute_since_last_turn(self, snap: Any) -> str:
        prev = self._last_turn_snapshot
        if not prev:
            return ""
        parts: list[str] = []
        elapsed = max(0, int(round(self._now() - float(prev.get("ts") or 0.0))))
        if elapsed > 0:
            parts.append(f"elapsed={elapsed}s")
        prev_hp = prev.get("health")
        cur_hp = getattr(snap, "health", None)
        if isinstance(prev_hp, (int, float)) and isinstance(cur_hp, (int, float)):
            hp_note = "(unchanged)" if abs(cur_hp - prev_hp) < 0.05 else ""
            parts.append(f"hp:{prev_hp:.1f}->{cur_hp:.1f}{hp_note}")
        prev_food = prev.get("food")
        cur_food = getattr(snap, "food", None)
        if isinstance(prev_food, (int, float)) and isinstance(cur_food, (int, float)):
            parts.append(f"food:{int(round(prev_food))}->{int(round(cur_food))}")
        prev_pos = prev.get("pos")
        cur_pos = getattr(snap, "pos", None)
        if (
            isinstance(prev_pos, tuple)
            and isinstance(cur_pos, (list, tuple))
            and len(cur_pos) == 3
            and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in cur_pos)
        ):
            moved = math.dist(prev_pos, (float(cur_pos[0]), float(cur_pos[1]), float(cur_pos[2])))
            parts.append(f"moved:{moved:.1f}m")
        return ", ".join(parts)[:96]

    def _owned_item_ids(self, snap: Any) -> set[str]:
        owned: set[str] = set()
        raw_eq = getattr(snap, "equipment", None)
        if isinstance(raw_eq, dict):
            for item in raw_eq.values():
                if isinstance(item, str) and item.strip():
                    owned.add(normalize_item_alias(item.strip().lower()))
        for entry in getattr(snap, "inventory_summary", ()) or ():
            if isinstance(entry, str) and ":" in entry:
                item_id = normalize_item_alias(entry.split(":", 1)[0].strip().lower())
                if item_id:
                    owned.add(item_id)
        for items in self._camp.chest_contents.values():
            for entry in items:
                if isinstance(entry, str) and ":" in entry:
                    item_id = normalize_item_alias(entry.split(":", 1)[0].strip().lower())
                    if item_id:
                        owned.add(item_id)
        return owned

    def _compute_progression_stage(self, snap: Any) -> str:
        """Compute deterministic achieved survival tier from snapshot, camp, and chests."""
        dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        owned = self._owned_item_ids(snap)
        if dim == "the_end":
            return "end_boss"
        if dim == "the_nether":
            if owned & {"blaze_rod", "blaze_powder", "ender_eye", "eye_of_ender"}:
                return "end_prep"
            return "nether"
        has_eyes = bool(owned & {"ender_eye", "eye_of_ender"}) or (
            ("blaze_rod" in owned or "blaze_powder" in owned) and "ender_pearl" in owned
        )
        if has_eyes:
            return "end_prep"
        has_diamond_pick = "diamond_pickaxe" in owned or "netherite_pickaxe" in owned
        has_nether_prep = has_diamond_pick and (
            "obsidian" in owned
            or "flint_and_steel" in owned
            or bool(getattr(snap, "has_water_bucket", False))
            or "water_bucket" in owned
        )
        if has_nether_prep:
            return "nether_prep"
        has_diamond_tier = bool(
            owned
            & {
                "diamond",
                "diamond_pickaxe",
                "diamond_sword",
                "diamond_chestplate",
                "netherite_pickaxe",
            }
        )
        if has_diamond_tier:
            return "diamond"
        has_iron_pick = "iron_pickaxe" in owned
        has_iron_combat = bool(owned & {"iron_sword", "iron_chestplate", "shield"})
        has_camp = "home" in self._waypoints and any(
            k == "chest" or k.startswith("chest_") for k in self._waypoints
        )
        if has_iron_pick and has_iron_combat and has_camp:
            return "shelter_camp"
        has_iron_tier = bool(
            owned
            & {
                "iron_pickaxe",
                "iron_sword",
                "iron_chestplate",
                "iron_helmet",
                "iron_leggings",
                "iron_boots",
            }
        )
        if has_iron_tier:
            return "iron"
        if "stone_pickaxe" in owned:
            return "stone"
        return "wood"

    def _state_payload(self, snap: Any, *, include_build_ideas: bool = True) -> dict[str, Any]:
        raw_eq = getattr(snap, "equipment", None)
        equipment = {k: v for k, v in raw_eq.items() if v} if isinstance(raw_eq, dict) else {}
        raw_inv = getattr(snap, "inventory_summary", None)
        inv = list(raw_inv[:16]) if isinstance(raw_inv, (list, tuple)) else []
        raw_res = getattr(snap, "nearby_resources", None)
        resources = list(raw_res[:12]) if isinstance(raw_res, (list, tuple)) else []
        raw_reflex = getattr(snap, "reflex_modes", None)
        reflex_modes = list(raw_reflex[:8]) if isinstance(raw_reflex, (list, tuple)) else []
        nearby_entities = list(snap.nearby_entities[:5])
        nearby_players = list(snap.nearby_players[:6])
        guard_target = getattr(snap, "guard_target", "")
        norm_dim = normalize_dimension(getattr(snap, "dimension", "")) or snap.dimension
        payload: dict[str, Any] = {
            "dimension": norm_dim,
            "pos": list(snap.pos) if isinstance(snap.pos, tuple) else snap.pos,
            "health": snap.health,
            "food": snap.food,
            "time_of_day": getattr(snap, "time_of_day", ""),
            "activity": snap.activity,
            "progression_stage": self._compute_progression_stage(snap),
            "inventory_summary": inv,
            "free_slots": getattr(snap, "free_slots", None),
            "combat_mode": getattr(snap, "combat_mode", "evade"),
        }
        if snap.active_task:
            payload["active_task"] = snap.active_task
        if equipment:
            payload["equipment"] = equipment
        if guard_target:
            payload["guard_target"] = guard_target
        if resources:
            payload["nearby_resources"] = resources
        if nearby_entities:
            payload["nearby_entities"] = nearby_entities
        if nearby_players:
            payload["nearby_players"] = nearby_players
        if snap.recent_chat_or_sign:
            payload["recent_chat_or_sign"] = snap.recent_chat_or_sign
        if snap.food is not None:
            payload["can_natural_regen"] = bool(snap.food >= 18)
        raw_safe_food = getattr(snap, "safe_food_count", None)
        if isinstance(raw_safe_food, int) and not isinstance(raw_safe_food, bool):
            payload["safe_food_count"] = raw_safe_food
        if getattr(snap, "wearing_gold_armor", False):
            payload["wearing_gold_armor"] = True
        if getattr(snap, "has_water_bucket", False):
            payload["has_water_bucket"] = True
        if getattr(snap, "is_sleeping", False):
            payload["is_sleeping"] = True
        raw_bed = getattr(snap, "nearby_bed_pos", None)
        if raw_bed is not None:
            bed_coords = self._coerce_waypoint_pos(raw_bed)
            if bed_coords is not None:
                payload["nearby_bed_pos"] = bed_coords
        if self._nav.consecutive_explore_count >= 2:
            payload["explore_streak"] = self._nav.consecutive_explore_count
        if getattr(snap, "in_water", False):
            payload["in_water"] = True
            cur_dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
            cur_pos = getattr(snap, "pos", None)
            if (
                self._last_surface_pos is not None
                and self._last_surface_dim == cur_dim
                and isinstance(cur_pos, (list, tuple))
                and len(cur_pos) == 3
                and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in cur_pos)
                and math.dist(
                    self._last_surface_pos,
                    (float(cur_pos[0]), float(cur_pos[1]), float(cur_pos[2])),
                )
                <= self.config.max_goto_distance
            ):
                payload["last_dry_pos"] = [int(round(v)) for v in self._last_surface_pos]
        if self._is_sheltered(snap):
            payload["in_shelter"] = True
        sky_exposed = getattr(snap, "sky_exposed", None)
        if isinstance(sky_exposed, bool):
            payload["sky_exposed"] = sky_exposed
        sky_light = getattr(snap, "sky_light", None)
        if isinstance(sky_light, int) and not isinstance(sky_light, bool):
            payload["sky_light"] = sky_light
        if reflex_modes:
            payload["reflex_modes"] = reflex_modes
        if self._has_active_goto_relay(snap) and isinstance(self._goto_relay, dict):
            relay_target = self._goto_relay["target"]
            relay_info: dict[str, Any] = {
                "target": [int(round(v)) for v in relay_target],
                "segments": int(self._goto_relay.get("segments") or 0),
            }
            cur_pos = getattr(snap, "pos", None)
            if (
                isinstance(cur_pos, (list, tuple))
                and len(cur_pos) == 3
                and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in cur_pos)
            ):
                relay_info["remaining_dist"] = round(
                    math.dist(
                        (float(cur_pos[0]), float(cur_pos[1]), float(cur_pos[2])),
                        relay_target,
                    ),
                    1,
                )
            payload["goto_relay"] = relay_info
        since_last = self._compute_since_last_turn(snap)
        if since_last:
            payload["since_last_turn"] = since_last
        waypoints = self._nearby_waypoints_for_state(snap)
        if waypoints:
            payload["waypoints"] = waypoints
        cur_dim_norm = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        raw_cave = getattr(snap, "cave_entry_pos", None)
        cave_entry_val = self._coerce_waypoint_pos(raw_cave) if raw_cave is not None else None
        if (
            cave_entry_val is None
            and self._active_cave_entry
            and self._active_cave_dim == cur_dim_norm
        ):
            cave_entry_val = list(self._active_cave_entry)
        if cave_entry_val is None:
            ce_wp = self._waypoints.get("cave_entry")
            if isinstance(ce_wp, dict):
                ce_dim = normalize_dimension(ce_wp.get("dimension") or "overworld") or "overworld"
                if ce_dim == cur_dim_norm:
                    cave_entry_val = self._coerce_waypoint_pos(ce_wp.get("pos"))
        if cave_entry_val is not None:
            payload["cave_entry_pos"] = cave_entry_val
        if self._camp.chest_contents:
            cur_dim = normalize_dimension(getattr(snap, "dimension", ""))
            chests_view: dict[str, list[str]] = {}
            for cname, items in self._camp.chest_contents.items():
                wp = self._waypoints.get(cname)
                if wp is not None:
                    wdim = normalize_dimension(wp.get("dimension") or "overworld") or "overworld"
                    if cur_dim and cur_dim != "unknown" and wdim != cur_dim:
                        continue
                if items:
                    chests_view[cname] = list(items[:8])
            if chests_view:
                payload["camp_chests"] = chests_view
        if self._progression.pending_build_ideas:
            if include_build_ideas:
                payload["pending_build_ideas"] = list(self._progression.pending_build_ideas[:5])
            else:
                payload["pending_build_ideas_count"] = len(self._progression.pending_build_ideas)
        return payload

    def _append_recent_turn(
        self,
        *,
        trigger: str,
        input_summary: str,
        say: str,
        action: str,
        reason: str,
        outcome: str = "",
    ) -> None:
        max_turns = max(1, self.config.max_history_turns)
        clean_outcome = _sanitize_text(outcome, max_tokens=30)[:80] if outcome else ""
        entry: dict[str, Any] = {
            "trigger": trigger,
            "input": _sanitize_text(input_summary, max_tokens=40),
            "say": say,
            "action": action,
            "reason": reason,
        }
        if clean_outcome:
            entry["outcome"] = clean_outcome
        self.recent_turns.append(entry)
        if len(self.recent_turns) > max_turns:
            self.recent_turns = self.recent_turns[-max_turns:]
        self.action_log.append(
            {
                "ts": round(float(self.plugin.clock()), 1),
                "trigger": _sanitize_text(trigger, max_tokens=10)[:24],
                "action": _sanitize_text(action, max_tokens=10)[:24],
                "outcome": clean_outcome,
                "reason": _sanitize_text(reason, max_tokens=20)[:60],
                "say": _sanitize_text(say, max_tokens=30)[:80] if say else "",
            }
        )

    def _has_ready_food(self, snap: Any) -> bool:
        if any(self._inventory_count(snap, food_id) >= 1 for food_id in _READY_SAFE_FOODS):
            return True
        # Distinguish cooked/ready vs raw safe food: if safe_food_count > 0 and no raw-only
        # foods account for all of it, the bot holds safe food pushed past top-16 summary.
        raw_safe = getattr(snap, "safe_food_count", None)
        if isinstance(raw_safe, int) and not isinstance(raw_safe, bool) and raw_safe > 0:
            raw_only_cnt = sum(
                self._inventory_count(snap, fid) for fid in (_ALL_SAFE_FOODS - _READY_SAFE_FOODS)
            )
            return raw_safe > raw_only_cnt
        return False

    def _has_any_safe_food(self, snap: Any) -> bool:
        raw_safe = getattr(snap, "safe_food_count", None)
        if isinstance(raw_safe, int) and not isinstance(raw_safe, bool):
            return raw_safe > 0
        return any(self._inventory_count(snap, food_id) >= 1 for food_id in _ALL_SAFE_FOODS)

    @staticmethod
    def _has_nearby_hostile(snap: Any) -> bool:
        entities = getattr(snap, "nearby_entities", ()) or ()
        return any(_parse_nearby_entity(ent).is_hostile for ent in entities)

    @staticmethod
    def _has_immediate_hostile(snap: Any) -> bool:
        entities = getattr(snap, "nearby_entities", ()) or ()
        return any(_is_immediate_hostile(_parse_nearby_entity(ent)) for ent in entities)

    @staticmethod
    def _has_phantom_threat(snap: Any) -> bool:
        entities = getattr(snap, "nearby_entities", ()) or ()
        for raw in entities:
            ent = _parse_nearby_entity(raw)
            if ent.name in _AERIAL_HOSTILE_MOBS and ent.name == "phantom" and not ent.blocked:
                if ent.dist_m is None or ent.dist_m <= 24.0:
                    return True
        return False

    def _has_actionable_food_option(
        self, snap: Any, *, food: float | None = None, health: float | None = None
    ) -> bool:
        del health
        if (
            self._inventory_count(snap, "wheat") >= 3
            or self._inventory_count(snap, "hay_block") >= 1
        ):
            return True
        total_raw = sum(self._inventory_count(snap, food_id) for food_id in _COOKABLE_RAW_FOODS)
        if total_raw <= 0:
            return False
        eff_food = food if food is not None else getattr(snap, "food", None)
        if (
            isinstance(eff_food, (int, float))
            and not isinstance(eff_food, bool)
            and float(eff_food) >= 18.0
        ):
            return total_raw >= 2
        return True

    def _has_basic_tool(self, snap: Any) -> bool:
        equip = getattr(snap, "equipment", None)
        main_hand = str(equip.get("main_hand") or "").lower() if isinstance(equip, dict) else ""
        if main_hand.endswith(("_pickaxe", "_sword", "_axe")):
            return True
        inv = getattr(snap, "inventory_summary", ()) or ()
        for entry in inv:
            item_id = str(entry).split(":", 1)[0].strip().lower()
            if item_id.endswith(("_pickaxe", "_sword", "_axe")):
                return True
        return False

    def _recent_death_count(self, now: float, *, window_seconds: float = 300.0) -> int:
        cutoff = now - window_seconds
        while self._recent_death_times and self._recent_death_times[0] < cutoff:
            self._recent_death_times.popleft()
        return len(self._recent_death_times)

    def _prune_recent_failures(self, now: float) -> None:
        window = max(0.0, float(self.config.failure_window_seconds))
        cutoff = now - window
        expired = [k for k, (_, ts) in self._recent_failure_counts.items() if ts < cutoff]
        for k in expired:
            self._recent_failure_counts.pop(k, None)

    def _record_action_failure(self, action: str, outcome_note: str, now: float) -> None:
        self._prune_recent_failures(now)
        raw_key = outcome_note.strip() if outcome_note else ""
        if not raw_key:
            key = f"{action}:failed"
        elif raw_key.startswith(f"{action}:"):
            key = raw_key
        else:
            key = f"{action}:{raw_key}"
        key = _sanitize_text(key, max_tokens=20)[:64]
        if not key:
            return
        prev_cnt, _ = self._recent_failure_counts.get(key, (0, 0.0))
        self._recent_failure_counts[key] = (prev_cnt + 1, now)
        if len(self._recent_failure_counts) > 8:
            oldest = min(
                self._recent_failure_counts,
                key=lambda k: self._recent_failure_counts[k][1],
            )
            if oldest != key:
                self._recent_failure_counts.pop(oldest, None)
        if key == self._last_failure_key:
            self._same_failure_streak += 1
        else:
            self._last_failure_key = key
            self._same_failure_streak = 1

    def _clear_failures_for_action(self, action: str) -> None:
        prefix = f"{action}:"
        to_remove = [k for k in self._recent_failure_counts if k.startswith(prefix)]
        for k in to_remove:
            self._recent_failure_counts.pop(k, None)

    def _recent_failures_summary(self, now: float | None = None) -> list[str]:
        cur_now = self._now() if now is None else float(now)
        self._prune_recent_failures(cur_now)
        repeated = [
            (k, cnt, ts) for k, (cnt, ts) in self._recent_failure_counts.items() if cnt >= 2
        ]
        if not repeated:
            return []
        repeated.sort(key=lambda item: (-item[1], -item[2]))
        return [f"{k}(x{cnt})" for k, cnt, _ in repeated[:4]]

    async def _try_sheltered_night_hold(self, *, snap: Any, threat_recheck: bool) -> bool:
        """Hold safely at 0-Token during night shelter cruises without calling screen/Hydrogen."""
        if not (self._is_sheltered(snap) and self._is_night_time(snap)):
            return False
        reflex = set(getattr(snap, "reflex_modes", ()) or ())
        urgent = (
            threat_recheck
            or bool(getattr(snap, "in_water", False))
            or bool({"hazard_fire", "hazard_water"} & reflex)
        )
        if urgent:
            return False
        self._chain_next_step = False
        self._recovery_retry_pending = False
        self._consecutive_cruise_skips += 1
        self.cruise_skipped_count += 1
        self._last_reason = "cruise_gate:sheltered_night_hold"
        await self._push_status_safe()
        return True

    async def _try_fast_goto_relay_continue(
        self, *, snap: Any, now: float, threat_recheck: bool
    ) -> bool:
        """0-Token continuation of an active segmented `goto` relay without L1/L2 quota burn."""
        if not (self._has_active_goto_relay(snap) and isinstance(self._goto_relay, dict)):
            return False
        if not self._goto_relay.get("auto_continue"):
            return False
        if (
            threat_recheck
            or self._is_sheltered(snap)
            or self._has_creeper_or_critical_hp(snap)
            or self._is_underground_stalled(snap)
        ):
            return False
        reflex = set(getattr(snap, "reflex_modes", ()) or ())
        if reflex & {
            "evade_active",
            "combat_retreat",
            "hazard_fire",
            "hazard_water",
            "hazard_lava",
            "hazard_suffocation",
            "hazard_freeze",
            "hazard_contact",
            "hazard_void",
        }:
            return False
        if self._evade_backoff_active:
            return False

        target = self._goto_relay["target"]
        cur_dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        from .play_brain_actions import _ActionContext

        decision = McBrainDecision(
            action="goto",
            x=float(target[0]),
            y=float(target[1]),
            z=float(target[2]),
            reason="自动续行分段前往",
        )
        ctx = _ActionContext(decision=decision, snap=snap, speaking_player="", cur_dim=cur_dim)
        exec_res = await self._handle_action_goto(ctx)
        res_reason_norm = (
            str(exec_res.last_res.get("reason") or "").strip().lower()
            if isinstance(exec_res.last_res, dict)
            else ""
        )
        is_threat_interrupt = (not exec_res.action_ok) and _is_threat_interrupt_reason(
            res_reason_norm
        )
        self._update_plan_after_action(
            decision=decision,
            action="goto",
            exec_res=exec_res,
            is_threat_interrupt=is_threat_interrupt,
        )
        outcome_note = await self._update_post_action_state(
            action="goto",
            exec_res=exec_res,
            is_threat_interrupt=is_threat_interrupt,
            is_shelter_blocked=False,
            is_still_in_water=False,
            snap=snap,
        )
        self.layer1_routed_count += 1
        self._last_reason = f"cruise_fast:{outcome_note or 'goto_continue'}"[:60]
        self._append_recent_turn(
            trigger="cruise",
            input_summary="cruise:goto_relay",
            say="",
            action="goto",
            reason=self._last_reason,
            outcome=outcome_note,
        )
        self._record_last_turn_snapshot(self.plugin.snapshot, "goto")
        if exec_res.action_ok and self._goto_relay is None:
            self._record_turn_recap(
                action="goto",
                action_ok=True,
                outcome_note=outcome_note,
                last_res=exec_res.last_res,
            )
        await self.flush_progression_milestones()
        await self._push_status_safe()
        return True

    async def _try_fast_drop_junk(self, *, snap: Any, now: float, threat_recheck: bool) -> bool:
        """0-Token cruise fast-path to clear excess junk when inventory free_slots <= 3."""
        free_slots = getattr(snap, "free_slots", None)
        if (
            free_slots is None
            or isinstance(free_slots, bool)
            or not isinstance(free_slots, int)
            or free_slots > 3
        ):
            return False
        if now < self._drop_junk_cooldown_until:
            return False
        if (now - self._last_drop_junk_at) < max(
            0.0, float(self.config.drop_junk_cooldown_seconds)
        ):
            return False
        if self._is_sheltered(snap) or bool(getattr(snap, "in_water", False)):
            return False
        if threat_recheck or self._has_creeper_or_critical_hp(snap):
            return False
        reflex = set(getattr(snap, "reflex_modes", ()) or ())
        activity = str(getattr(snap, "activity", "") or "").strip()
        is_evade_active = (
            self._evade_backoff_active
            or "evade_active" in reflex
            or "combat_retreat" in reflex
            or activity in ("躲避怪物", "举盾躲避", "远离苦力怕", "远离威胁")
        )
        if is_evade_active:
            return False

        self._last_drop_junk_at = now
        self._drop_junk_cooldown_until = now + max(
            0.0, float(self.config.drop_junk_cooldown_seconds)
        )
        res = await self._dispatch_goal_result({"action_type": "drop_junk"})
        action_ok = self._receipt_ok(res)
        outcome_note = self._format_drop_junk_outcome(res)
        if action_ok:
            self.layer1_routed_count += 1
            self._no_junk_cooldown_until = -1e9
            self._consecutive_failures = 0
            self._last_failure_key = ""
            self._same_failure_streak = 0
            self._clear_failures_for_action("drop_junk")
            self._last_reason = "cruise_fast:drop_junk"
        else:
            res_reason = str((res or {}).get("reason") or "failed").strip().lower()
            if res_reason == "no_junk_to_drop":
                self._drop_junk_cooldown_until = now + max(
                    float(self.config.drop_junk_cooldown_seconds),
                    float(self.config.drop_junk_no_junk_cooldown_seconds),
                )
                self._no_junk_cooldown_until = self._drop_junk_cooldown_until
                self._recovery_retry_pending = True
                self._record_action_failure(
                    "drop_junk", outcome_note or "drop_junk:no_junk_to_drop", now
                )
            self._last_reason = f"cruise_fast:{outcome_note or 'drop_junk:failed'}"[:60]
        self._append_recent_turn(
            trigger="cruise",
            input_summary="cruise",
            say="",
            action="drop_junk",
            reason=self._last_reason,
            outcome=outcome_note,
        )
        self._record_last_turn_snapshot(self.plugin.snapshot, "drop_junk")
        await self._push_status_safe()
        return True

    async def _try_fast_survival_milestone(
        self,
        *,
        event_batch: list[dict[str, Any]],
        snap: Any,
        now: float,
    ) -> bool:
        if not event_batch:
            return False
        etypes = [str(ev.get("event_type") or "") for ev in event_batch]
        allowed_fast = _FAST_SURVIVAL_MILESTONES | _EVADE_FAST_MILESTONES
        if not all(et in allowed_fast for et in etypes):
            return False
        cur_mode = getattr(snap, "combat_mode", "evade")
        has_players = bool(getattr(snap, "nearby_players", ()) or ())
        if any(et in _EVADE_FAST_MILESTONES for et in etypes):
            # When already in evade mode (or solo death), handle at 0-Token instead of waking
            # Layer 2 repeatedly to emit no-op evade decisions.
            if cur_mode != "evade" and (has_players or "mc_death" not in etypes):
                return False
        # Allow Layer 2 to craft bread or smelt raw meat on mc_low_food unless currently
        # sheltering at night or actively evading threats (and never churn on food>=18 + 1 meat).
        if "mc_low_food" in etypes:
            low_ev_pre = next(
                (ev for ev in reversed(event_batch) if ev.get("event_type") == "mc_low_food"), {}
            )
            pre_food = low_ev_pre.get("food")
            if not isinstance(pre_food, (int, float)) or isinstance(pre_food, bool):
                pre_food = getattr(snap, "food", None)
            pre_food_f = (
                float(pre_food)
                if isinstance(pre_food, (int, float)) and not isinstance(pre_food, bool)
                else None
            )
            if self._has_actionable_food_option(snap, food=pre_food_f):
                reflex_now = set(getattr(snap, "reflex_modes", ()) or ())
                in_shelter_night = self._is_sheltered(snap) and self._is_night_time(snap)
                if not (
                    in_shelter_night or "evade_active" in reflex_now or self._evade_backoff_active
                ):
                    return False

        # Never swallow night-exposed or phantom health emergencies into a silent 0-Token evade.
        if "mc_health_alert" in etypes and "mc_death" not in etypes:
            night_exposed = (
                self._is_night_time(snap)
                and not self._is_sheltered(snap)
                and getattr(snap, "sky_exposed", None) is not False
            )
            if night_exposed or self._has_phantom_threat(snap):
                self._shelter.urgent_shelter_retry_pending = True
                return False

        clean_say = ""
        if "mc_death" in etypes:
            primary = "mc_death"
            self.reset_on_death()
            self._recent_death_times.append(now)
            if (
                not self._is_sheltered(snap)
                and self._recent_death_count(now, window_seconds=180.0) >= 2
                and (now - self._last_death_escalate_at) >= 90.0
            ):
                self._last_death_escalate_at = now
                return False
            if cur_mode != "evade":
                await self._dispatch_goal_safe({"action_type": "evade"})
            if has_players and (now - self._last_death_chat_at) >= 60.0:
                self._last_death_chat_at = now
                clean_say = "呜哇不小心被怪打回重生点了，我先小心躲开喵~"
        elif "mc_health_alert" in etypes:
            primary = "mc_health_alert"
            self._chain_next_step = False
            self._recovery_retry_pending = False
            if (now - self._last_evade_flee_at) >= 15.0:
                self._last_evade_flee_at = now
                await self._dispatch_goal_safe({"action_type": "evade"})
            if (
                has_players
                and (now - self._last_combat_retreat_chat_at)
                >= self.config.combat_retreat_cooldown_seconds
            ):
                self._last_combat_retreat_chat_at = now
                clean_say = "血量告急！我先往远处拉开距离躲一下喵~"
        elif "mc_creeper_alert" in etypes:
            primary = "mc_creeper_alert"
            if (
                has_players
                and (now - self._last_creeper_alert_chat_at)
                >= self.config.creeper_alert_cooldown_seconds
            ):
                self._last_creeper_alert_chat_at = now
                clean_say = "小心！附近有苦力怕，我先拉开距离躲着点喵！"
        elif "mc_combat_retreat" in etypes:
            primary = "mc_combat_retreat"
            if (
                has_players
                and (now - self._last_combat_retreat_chat_at)
                >= self.config.combat_retreat_cooldown_seconds
            ):
                self._last_combat_retreat_chat_at = now
                clean_say = "血量有点危险，我先撤退吃口东西回回血喵！"
        else:
            primary = "mc_low_food"
            low_ev = next(
                (ev for ev in reversed(event_batch) if ev.get("event_type") == primary), {}
            )
            safe_cnt = low_ev.get("safe_food_count")
            raw_food = low_ev.get("food")
            if not isinstance(raw_food, (int, float)) or isinstance(raw_food, bool):
                raw_food = getattr(snap, "food", None)
            is_actually_hungry = (
                isinstance(raw_food, (int, float))
                and not isinstance(raw_food, bool)
                and float(raw_food) < 16.0
            )
            if (
                isinstance(raw_food, (int, float))
                and not isinstance(raw_food, bool)
                and float(raw_food) >= 16.0
            ):
                # Well-fed reserve warning: suppress silently without polluting _last_reason/recap.
                return True
            if (
                has_players
                and is_actually_hungry
                and (now - self._last_low_food_chat_at) >= self.config.low_food_cooldown_seconds
            ):
                self._last_low_food_chat_at = now
                clean_say = (
                    "背包里没吃的啦，好饿喵~"
                    if safe_cnt == 0
                    else "包里吃的快见底啦，待会儿得找点食物补充一下喵~"
                )

        if clean_say:
            await self._dispatch_goal_safe({"action_type": "chat", "message": clean_say})
            self._record_outbound_say(clean_say, now)
        self._last_reason = f"fast_milestone:{primary}"
        self._record_turn_recap(event_batch=event_batch, clean_say=clean_say)
        await self._push_status_safe()
        return True

    async def _screen_if_needed(
        self,
        *,
        trigger: str,
        snap: Any,
        chat_batch: list[tuple[str, str]],
        event_batch: list[dict[str, Any]],
    ) -> tuple[Literal["passed", "blocked", "transient"], str, ScreenDecisionResult | None]:
        template_id: str | None = None
        if trigger == "cruise":
            template_id = _MC_CRUISE_GATE_TEMPLATE
            screen_payload: dict[str, Any] = {
                "trigger": trigger,
                "session_intent": _sanitize_text(self.plugin.session_intent, max_tokens=40),
                "state": self._state_payload(snap, include_build_ideas=False),
                "recent_turns": list(self.recent_turns[-self.config.max_history_turns :]),
            }
            if self._active_plan:
                screen_payload["active_plan"] = self._active_plan
            recent_failures = self._recent_failures_summary()
            if recent_failures:
                screen_payload["recent_failures"] = recent_failures
        elif trigger == "player_chat" and chat_batch:
            template_id = _MC_CHAT_INTENT_TEMPLATE
            screen_payload = {
                "trigger": trigger,
                "player_chats": [{"player": p, "message": m} for p, m in chat_batch],
                "combat_mode": getattr(snap, "combat_mode", "evade"),
                "guard_target": getattr(snap, "guard_target", ""),
            }
            if snap.recent_chat_or_sign:
                screen_payload["recent_chat_or_sign"] = snap.recent_chat_or_sign
        else:
            if not chat_batch and not snap.recent_chat_or_sign:
                return "passed", "", None
            screen_payload = {"trigger": trigger}
            if chat_batch:
                screen_payload["player_chats"] = [
                    {"player": p, "message": m} for p, m in chat_batch
                ]
            if snap.recent_chat_or_sign:
                screen_payload["recent_chat_or_sign"] = snap.recent_chat_or_sign
            if event_batch:
                screen_payload["events"] = event_batch

        screen_kwargs: dict[str, Any] = {"budget_lane": "proactive", "purpose": "source"}
        if template_id is not None:
            screen_kwargs["decision_template"] = template_id

        try:
            res = await self.plugin.client.ai_screen(screen_payload, **screen_kwargs)
        except PluginRpcError as exc:
            if _is_transient_ai_error(exc.code):
                return "transient", exc.code, None
            return "blocked", exc.code, None

        parsed = parse_screen_decision_result(res)
        if not parsed.passed:
            return "blocked", "passed_false", None
        return "passed", "", parsed

    @staticmethod
    def _receipt_ok(res: dict[str, Any] | None) -> bool:
        return isinstance(res, dict) and res.get("ok") is True and res.get("accepted", True) is True

    def _is_bag_full_need_chest(self, snap: Any) -> bool:
        """True when inventory has <=3 free slots and drop_junk already found no droppable junk."""
        free_slots = getattr(snap, "free_slots", None)
        if (
            free_slots is None
            or isinstance(free_slots, bool)
            or not isinstance(free_slots, int)
            or free_slots > 3
        ):
            return False
        if self._is_sheltered(snap) or bool(getattr(snap, "in_water", False)):
            return False
        if self._now() < self._no_junk_cooldown_until:
            return True
        last_outcome = str(self.recent_turns[-1].get("outcome") or "") if self.recent_turns else ""
        return last_outcome == "drop_junk:no_junk_to_drop"

    def _has_existing_camp_chest(self, snap: Any) -> bool:
        cur_dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        for k, wp in self._waypoints.items():
            if not (k == "chest" or k.startswith("chest_")):
                continue
            wdim = normalize_dimension(wp.get("dimension") or "overworld") or "overworld"
            if wdim == cur_dim:
                return True
        return False

    def _attach_bag_full_advice(self, hint_payload: dict[str, Any], snap: Any = None) -> None:
        if snap is not None and self._has_existing_camp_chest(snap):
            hint_payload["bag_full_advice"] = (
                "Inventory is full with no droppable junk; return to an existing camp chest "
                "(goto chest waypoint) and deposit non-junk surplus (action='chest', "
                "mode='deposit') instead of crafting a new scattered chest."
            )
            return
        hint_payload["bag_full_advice"] = (
            "Inventory is full with no droppable junk; deposit non-junk surplus into a nearby "
            "or camp chest (action='chest', mode='deposit') or place a chest near home."
        )

    def _prune_nav_interrupts(self, now: float) -> None:
        window = max(0.0, float(self.config.failure_window_seconds))
        cutoff = now - window
        q = self._nav.nav_interrupt_times
        while q and q[0][0] < cutoff:
            q.popleft()

    def _record_underground_nav_interrupt(self, action: str, reason: str, now: float) -> None:
        self._prune_nav_interrupts(now)
        key = _sanitize_text(f"{action}:{reason or 'interrupted'}", max_tokens=16)[:48]
        self._nav.nav_interrupt_times.append((now, key))

    def _count_recent_underground_nav_failures(self, now: float | None = None) -> int:
        cur_now = self._now() if now is None else float(now)
        self._prune_nav_interrupts(cur_now)
        self._prune_recent_failures(cur_now)
        total = len(self._nav.nav_interrupt_times)
        for key, (cnt, _ts) in self._recent_failure_counts.items():
            if not (key.startswith("goto:") or key.startswith("explore:")):
                continue
            reason_part = key.split(":", 1)[1].lower()
            if any(tok in reason_part for tok in _UNDERGROUND_NAV_FAIL_TOKENS):
                total += cnt
        return total

    def _is_underground_overworld(self, snap: Any) -> bool:
        dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        if dim != "overworld":
            return False
        if self._is_sheltered(snap):
            return False
        return getattr(snap, "sky_exposed", None) is False

    def _is_underground_stalled(self, snap: Any, now: float | None = None) -> bool:
        if not self._is_underground_overworld(snap):
            return False
        return self._count_recent_underground_nav_failures(now) >= 2

    @staticmethod
    def _attach_underground_escape_advice(hint_payload: dict[str, Any], snap: Any) -> None:
        pos = getattr(snap, "pos", None)
        cur_y = (
            int(math.floor(float(pos[1])))
            if isinstance(pos, (list, tuple))
            and len(pos) == 3
            and isinstance(pos[1], (int, float))
            and not isinstance(pos[1], bool)
            and math.isfinite(float(pos[1]))
            else 64
        )
        target_y = min(120, cur_y + 16) if cur_y < 120 else min(320, cur_y + 16)
        hint_payload["underground_escape_advice"] = (
            f"Cave exit is blocked or repeatedly interrupted underground (cur_y={cur_y}, "
            f"sky_exposed=False); use action='mine', mode='staircase', target_y={target_y}, "
            "count=12 to dig a safe upward staircase away from creepers back to the surface."
        )

    def _finalize_cruise_escalation_hint(
        self,
        hint_payload: dict[str, Any],
        snap: Any,
    ) -> dict[str, Any]:
        if self._is_underground_stalled(snap):
            self._attach_underground_escape_advice(hint_payload, snap)
            if not hint_payload.get("hint"):
                hint_payload["hint"] = "underground_escape_advice"
        return hint_payload

    def _needs_model_judgment_on_idle(self, snap: Any, *, threat_recheck: bool = False) -> str:
        """Return a non-empty escalation reason when Layer 1 should not silently skip Layer 2."""
        if str(getattr(snap, "active_task", "") or "").strip():
            return ""
        if self._is_sheltered(snap):
            dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
            tod = str(getattr(snap, "time_of_day", "") or "").strip().lower()
            if dim != "overworld" or tod in ("day", "sunrise"):
                return "shelter_exit_needed"
            return ""
        if self._post_death_recovery_pending:
            return "post_death_recovery"
        if self._shelter.urgent_shelter_retry_pending:
            return "night_shelter_recovery"
        if threat_recheck or self._threat_interrupt_pending:
            return "threat_interrupted_reevaluate"
        if getattr(snap, "in_water", False):
            return "in_water_needs_land"
        if (
            self._is_night_time(snap)
            and getattr(snap, "sky_exposed", None) is not False
            and not self._underground_active
            and not bool(getattr(snap, "is_sleeping", False))
            and (
                self._has_phantom_threat(snap)
                or self._has_immediate_hostile(snap)
                or (
                    isinstance(getattr(snap, "health", None), (int, float))
                    and not isinstance(getattr(snap, "health", None), bool)
                    and float(snap.health) <= 14.0
                )
                or not getattr(snap, "nearby_players", ())
            )
        ):
            return "night_exposed_need_sleep_or_shelter"
        if self._is_underground_stalled(snap):
            return "underground_escape_advice"
        if self._evade_noop_streak >= 2 or (
            self._evade_noop_streak >= 1 and self._is_underground_overworld(snap)
        ):
            return "evade_stalled_escape_or_reposition"
        if self._has_active_goto_relay(snap):
            return "goto_relay_pending"
        if self._is_bag_full_need_chest(snap):
            return "bag_full_need_chest"
        hp = getattr(snap, "health", None)
        food = getattr(snap, "food", None)
        no_safe_food = not self._has_any_safe_food(snap)
        if (
            isinstance(hp, (int, float))
            and not isinstance(hp, bool)
            and hp <= 10
            and isinstance(food, (int, float))
            and not isinstance(food, bool)
            and food < 18
            and no_safe_food
        ):
            return "low_hp_cannot_regen_no_food"
        if len(self.recent_turns) >= 2 and all(
            t.get("action") in ("stay", "idle", "observe") for t in self.recent_turns[-2:]
        ):
            return "stalled_idle_turns"
        if not getattr(snap, "nearby_players", ()):
            now = self._now()
            if (
                self._recent_death_count(now, window_seconds=300.0) >= 2
                and (now - self._last_death_escalate_at) >= 90.0
            ):
                self._last_death_escalate_at = now
                return "recent_deaths_need_shelter_or_gear"
            if (
                self._consecutive_cruise_skips >= 3
                and self._consecutive_failures < 2
                and self._same_failure_streak < 2
                and (
                    not self._has_basic_tool(snap)
                    or bool(self._active_plan)
                    or bool(self.plugin.session_intent)
                    or self._compute_progression_stage(snap) != "end_boss"
                )
            ):
                return "solo_progression_after_skips"
        return ""

    async def _route_cruise_decision(
        self,
        parsed: ScreenDecisionResult | None,
        *,
        snap: Any,
        threat_recheck: bool = False,
        threat_mob: str = "",
    ) -> tuple[Literal["skip", "handled", "escalate"], dict[str, Any] | None]:
        if parsed is None or not parsed.decisions:
            return "escalate", None

        min_conf = self.config.decision_min_confidence
        direct_conf = self.config.decision_direct_action_confidence
        replan = parsed.get_noul("should_replan", min_confidence=min_conf)
        stance = parsed.get_choice("stance", min_confidence=min_conf)
        stance_conf = parsed.confidence_of("stance")
        cur_mode = getattr(snap, "combat_mode", "evade")
        cur_guard = getattr(snap, "guard_target", "")
        is_sheltered_night = self._is_sheltered(snap) and self._is_night_time(snap)
        last_outcome = str(self.recent_turns[-1].get("outcome") or "") if self.recent_turns else ""
        was_still_in_water = last_outcome == "explore:still_in_water"

        # 1. High-confidence emergency defensive retreat takes precedence over no-replan skip.
        if stance == "retreat_eat" and stance_conf >= direct_conf:
            has_ready_food = self._has_ready_food(snap)
            has_immediate_hostile = self._has_immediate_hostile(snap)
            is_night = self._is_night_time(snap)
            in_water = bool(getattr(snap, "in_water", False))
            cur_hp = getattr(snap, "health", None)
            cur_food = getattr(snap, "food", None)
            prev_snap = self._last_turn_snapshot
            prev_was_evade_or_retreat = (
                self._last_reason == "cruise_gate:retreat_eat"
                or (isinstance(prev_snap, dict) and prev_snap.get("action") == "evade")
                or (bool(self.recent_turns) and self.recent_turns[-1].get("action") == "evade")
            )
            prev_hp = prev_snap.get("health") if isinstance(prev_snap, dict) else None
            prev_food = prev_snap.get("food") if isinstance(prev_snap, dict) else None
            hp_unchanged = (
                isinstance(cur_hp, (int, float))
                and not isinstance(cur_hp, bool)
                and isinstance(prev_hp, (int, float))
                and not isinstance(prev_hp, bool)
                and abs(float(cur_hp) - float(prev_hp)) < 0.05
            )
            food_unchanged = (
                isinstance(cur_food, (int, float))
                and not isinstance(cur_food, bool)
                and isinstance(prev_food, (int, float))
                and not isinstance(prev_food, bool)
                and abs(float(cur_food) - float(prev_food)) < 0.05
            )
            repeated_unchanged_evade = prev_was_evade_or_retreat and hp_unchanged and food_unchanged
            non_critical_not_hungry = (
                isinstance(cur_food, (int, float))
                and not isinstance(cur_food, bool)
                and float(cur_food) >= 15.0
                and isinstance(cur_hp, (int, float))
                and not isinstance(cur_hp, bool)
                and float(cur_hp) > 14.0
                and not has_immediate_hostile
            )
            underground_nav_fails = (
                self._count_recent_underground_nav_failures()
                if self._is_underground_overworld(snap)
                else 0
            )
            underground_stalled = underground_nav_fails >= 2
            underground_stuck = underground_stalled or (
                underground_nav_fails >= 1 and not has_immediate_hostile
            )
            if cur_mode == "evade" and (
                in_water
                or underground_stuck
                or repeated_unchanged_evade
                or non_critical_not_hungry
                or (self._has_phantom_threat(snap) and not self._is_sheltered(snap))
                or (not has_ready_food and (not has_immediate_hostile or is_night))
            ):
                if in_water:
                    hint_code = "in_water_needs_land"
                elif self._has_phantom_threat(snap) and not self._is_sheltered(snap):
                    hint_code = "phantom_overhead_need_shelter_or_roof"
                elif underground_stalled:
                    hint_code = "underground_escape_advice"
                elif repeated_unchanged_evade or non_critical_not_hungry or underground_stuck:
                    hint_code = "evade_stalled_escape_or_reposition"
                else:
                    hint_code = "already_in_evade_choose_shelter_or_gather"
                hint_payload: dict[str, Any] = {
                    "template": _MC_CRUISE_GATE_TEMPLATE,
                    "stance": "retreat_eat",
                    "already_evading": True,
                    "hint": hint_code,
                }
                if in_water and was_still_in_water:
                    hint_payload["still_in_water"] = True
                if underground_stuck:
                    self._attach_underground_escape_advice(hint_payload, snap)
                return "escalate", self._finalize_cruise_escalation_hint(hint_payload, snap)
            dispatched_evade = False
            evade_actually_fled = False
            evade_outcome = ""
            if cur_mode != "evade" or has_immediate_hostile:
                res = await self._dispatch_goal_result({"action_type": "evade"})
                if not self._receipt_ok(res):
                    reason = str((res or {}).get("reason") or "dispatch_rejected")
                    self._last_reason = f"cruise_gate:retreat_rejected:{reason}"[:60]
                    await self._push_status_safe()
                    return "handled", None
                dispatched_evade = True
                fled_flag = isinstance(res, dict) and bool(res.get("fled_to"))
                threats_flag = isinstance(res, dict) and res.get("threats_nearby") is True
                already_flag = isinstance(res, dict) and (
                    bool(res.get("already_evading")) or cur_mode == "evade"
                )
                evade_actually_fled = fled_flag or threats_flag
                if fled_flag:
                    evade_outcome = "evade:fled"
                    self._evade_noop_streak = 0
                elif already_flag and not threats_flag:
                    evade_outcome = "evade:already_active_no_threat"
                    self._evade_noop_streak += 1
                else:
                    evade_outcome = "evade:active"
                    self._evade_noop_streak = 0
            self.layer1_routed_count += 1
            switched_from_guard = cur_mode != "evade" and dispatched_evade
            # Only engage 2.5x evade backoff when we actually evaded a threat or switched mode;
            # a calm or confirmed no-op eat wait must not stall progression for 375s.
            self._evade_backoff_active = bool(switched_from_guard or evade_actually_fled)
            self._chain_next_step = False
            self._recovery_retry_pending = False
            self._last_reason = "cruise_gate:retreat_eat"
            if dispatched_evade:
                self._append_recent_turn(
                    trigger="cruise",
                    input_summary="cruise",
                    say="",
                    action="evade",
                    reason="cruise_gate:retreat_eat",
                    outcome=evade_outcome,
                )
            self._record_last_turn_snapshot(self.plugin.snapshot, "evade")
            await self._push_status_safe()
            return "handled", None

        # 2. Confident keep_current or should_replan=False -> skip Layer 2 unless stuck/stalled.
        if stance == "keep_current" or replan is False:
            escalate_hint = self._needs_model_judgment_on_idle(snap, threat_recheck=threat_recheck)
            if escalate_hint:
                hint_payload = {
                    "template": _MC_CRUISE_GATE_TEMPLATE,
                    "stance": stance or "no_replan",
                    "hint": escalate_hint,
                }
                if escalate_hint == "in_water_needs_land" and was_still_in_water:
                    hint_payload["still_in_water"] = True
                if escalate_hint == "threat_interrupted_reevaluate" and threat_mob:
                    hint_payload["threat_mob"] = threat_mob
                if escalate_hint == "bag_full_need_chest":
                    self._attach_bag_full_advice(hint_payload, snap)
                return "escalate", self._finalize_cruise_escalation_hint(hint_payload, snap)
            self._chain_next_step = False
            self._recovery_retry_pending = False
            self._consecutive_cruise_skips += 1
            self.cruise_skipped_count += 1
            self._last_reason = (
                "cruise_gate:keep_current" if stance == "keep_current" else "cruise_gate:no_replan"
            )
            await self._push_status_safe()
            return "skip", None

        # 2b. Inside a sealed night shelter pit, do NOT wake Layer 2 for gather/craft_gear loops
        # (e.g., repeated `acquire bed` / tree chopping / 3x3 crafting table placement).
        reflex_now = set(getattr(snap, "reflex_modes", ()) or ())
        shelter_urgent = (
            threat_recheck
            or bool(getattr(snap, "in_water", False))
            or bool({"hazard_fire", "hazard_water"} & reflex_now)
        )
        if (
            is_sheltered_night
            and not shelter_urgent
            and (stance in ("craft_gear", "gather") or (stance is None and replan is True))
        ):
            self._chain_next_step = False
            self._recovery_retry_pending = False
            self._consecutive_cruise_skips += 1
            self.cruise_skipped_count += 1
            self._last_reason = "cruise_gate:sheltered_night_hold"
            await self._push_status_safe()
            return "skip", None

        # 3. High-confidence pure combat mode switches -> handle at Layer 1 without waking Layer 2.
        if stance in ("guard_player", "fight_hostiles") and stance_conf >= direct_conf:
            if self._has_creeper_or_critical_hp(snap):
                if self._has_phantom_threat(snap) and not self._is_sheltered(snap):
                    return "escalate", self._finalize_cruise_escalation_hint(
                        {
                            "template": _MC_CRUISE_GATE_TEMPLATE,
                            "stance": stance,
                            "hint": "phantom_overhead_need_shelter_or_roof",
                        },
                        snap,
                    )
                if cur_mode == "guard":
                    await self._dispatch_goal_result({"action_type": "evade"})
                self.layer1_routed_count += 1
                self._evade_backoff_active = True
                self._chain_next_step = False
                self._recovery_retry_pending = False
                self._last_reason = "cruise_gate:safety_conservative_evade"
                await self._push_status_safe()
                return "handled", None

            target = ""
            if stance == "guard_player":
                nearby = getattr(snap, "nearby_players", ()) or ()
                target = next((p for p in nearby if _PLAYER_NAME_RE.fullmatch(str(p))), "")
            if cur_mode == "guard" and (not target or cur_guard == target):
                self.cruise_skipped_count += 1
                self._last_reason = f"cruise_gate:{stance}:already_active"
                await self._push_status_safe()
                return "skip", None

            params: dict[str, Any] = {"action_type": "guard"}
            if target:
                params["target_player"] = target
            res = await self._dispatch_goal_result(params)
            if not self._receipt_ok(res):
                reason = str((res or {}).get("reason") or "dispatch_rejected")
                log.warning(
                    "event=mc_brain_cruise_dispatch_rejected stance=%s reason=%s", stance, reason
                )
                self._last_reason = f"cruise_gate:{stance}_rejected:{reason}"[:60]
                await self._push_status_safe()
                return "handled", None
            self.layer1_routed_count += 1
            self._evade_backoff_active = False
            self._last_reason = f"cruise_gate:{stance}"
            self._append_recent_turn(
                trigger="cruise",
                input_summary="cruise",
                say="",
                action="guard",
                reason=self._last_reason,
            )
            await self._push_status_safe()
            return "handled", None

        # 4. Parameterized actions (gather/craft_gear) or mid-confidence stances -> Layer 2.
        if stance is not None:
            hint_payload = {
                "template": _MC_CRUISE_GATE_TEMPLATE,
                "stance": stance,
                "confidence": round(stance_conf, 3),
            }
            if threat_recheck:
                hint_payload["hint"] = "threat_interrupted_reevaluate"
                if threat_mob:
                    hint_payload["threat_mob"] = threat_mob
            elif getattr(snap, "in_water", False) and was_still_in_water:
                hint_payload["hint"] = "in_water_needs_land"
                hint_payload["still_in_water"] = True
            elif self._is_bag_full_need_chest(snap):
                hint_payload["hint"] = "bag_full_need_chest"
                self._attach_bag_full_advice(hint_payload, snap)
            return "escalate", self._finalize_cruise_escalation_hint(hint_payload, snap)

        # 5. Low-confidence stance degradation: escalate if should_replan is confident True,
        # otherwise fall back to conservative mode without spending Layer 2 tokens.
        if replan is True:
            hint_payload = {
                "template": _MC_CRUISE_GATE_TEMPLATE,
                "stance": "uncertain",
                "confidence": round(stance_conf, 3),
            }
            if threat_recheck:
                hint_payload["hint"] = "threat_interrupted_reevaluate"
                if threat_mob:
                    hint_payload["threat_mob"] = threat_mob
            elif self._is_bag_full_need_chest(snap):
                hint_payload["hint"] = "bag_full_need_chest"
                self._attach_bag_full_advice(hint_payload, snap)
            return "escalate", self._finalize_cruise_escalation_hint(hint_payload, snap)

        hp = getattr(snap, "health", None)
        if (
            isinstance(hp, (int, float))
            and not isinstance(hp, bool)
            and hp <= 10
            and cur_mode == "guard"
        ):
            await self._dispatch_goal_safe({"action_type": "evade"})
            self._consecutive_cruise_skips += 1
            self.cruise_skipped_count += 1
            self._last_reason = "cruise_gate:low_confidence_conservative"
            await self._push_status_safe()
            return "skip", None
        escalate_hint = self._needs_model_judgment_on_idle(snap, threat_recheck=threat_recheck)
        if escalate_hint:
            hint_payload = {
                "template": _MC_CRUISE_GATE_TEMPLATE,
                "stance": "uncertain",
                "confidence": round(stance_conf, 3),
                "hint": escalate_hint,
            }
            if escalate_hint == "in_water_needs_land" and was_still_in_water:
                hint_payload["still_in_water"] = True
            if escalate_hint == "threat_interrupted_reevaluate" and threat_mob:
                hint_payload["threat_mob"] = threat_mob
            if escalate_hint == "bag_full_need_chest":
                self._attach_bag_full_advice(hint_payload)
            return "escalate", self._finalize_cruise_escalation_hint(hint_payload, snap)
        self._consecutive_cruise_skips += 1
        self.cruise_skipped_count += 1
        self._last_reason = "cruise_gate:low_confidence_conservative"
        await self._push_status_safe()
        return "skip", None

    async def _route_chat_intent(
        self,
        parsed: ScreenDecisionResult | None,
        *,
        snap: Any,
        chat_batch: list[tuple[str, str]],
        speaking_player: str,
    ) -> tuple[Literal["handled", "escalate"], dict[str, Any] | None]:
        if parsed is None or not parsed.decisions:
            return "escalate", None

        min_conf = self.config.decision_min_confidence
        direct_conf = self.config.decision_direct_action_confidence
        intent = parsed.get_choice("chat_intent", min_confidence=min_conf)
        intent_conf = parsed.confidence_of("chat_intent")
        if intent is None:
            return "escalate", None

        combined_msg = " ".join(msg for _, msg in chat_batch).strip()
        is_simple_mode_cmd = len(combined_msg) <= 24 and not any(
            hint in combined_msg for hint in _CHAT_DETAIL_HINTS
        )
        input_summary = "; ".join(f"{p}:{m}" for p, m in chat_batch)

        if intent == "evade_retreat" and intent_conf >= direct_conf and is_simple_mode_cmd:
            res = await self._dispatch_goal_result({"action_type": "evade"})
            if not self._receipt_ok(res):
                reason = str((res or {}).get("reason") or "dispatch_rejected")
                log.warning(
                    "event=mc_brain_chat_intent_rejected intent=evade_retreat reason=%s", reason
                )
                self._last_reason = f"chat_intent:evade_rejected:{reason}"[:60]
                await self._push_status_safe()
                return "handled", None
            clean_say = "好哒，我先切到躲避模式注意安全喵~"
            await self._dispatch_goal_safe({"action_type": "chat", "message": clean_say})
            self._record_outbound_say(clean_say, self._now())
            self.layer1_routed_count += 1
            self._evade_backoff_active = True
            self._chain_next_step = False
            self._recovery_retry_pending = False
            self._last_reason = "chat_intent:evade_retreat"
            self._append_recent_turn(
                trigger="player_chat",
                input_summary=input_summary,
                say=clean_say,
                action="evade",
                reason=self._last_reason,
            )
            self._record_turn_recap(chat_batch=chat_batch, clean_say=clean_say)
            await self._push_status_safe()
            return "handled", None

        if (
            intent == "guard_player"
            and intent_conf >= direct_conf
            and is_simple_mode_cmd
            and not self._has_creeper_or_critical_hp(snap)
        ):
            target = speaking_player.strip()
            if not _PLAYER_NAME_RE.fullmatch(target):
                nearby = getattr(snap, "nearby_players", ()) or ()
                target = next((p for p in nearby if _PLAYER_NAME_RE.fullmatch(str(p))), "")
            params: dict[str, Any] = {"action_type": "guard"}
            if _PLAYER_NAME_RE.fullmatch(target):
                params["target_player"] = target
            res = await self._dispatch_goal_result(params)
            if not self._receipt_ok(res):
                reason = str((res or {}).get("reason") or "dispatch_rejected")
                log.warning(
                    "event=mc_brain_chat_intent_rejected intent=guard_player reason=%s", reason
                )
                self._last_reason = f"chat_intent:guard_rejected:{reason}"[:60]
                await self._push_status_safe()
                return "handled", None
            clean_say = "收到，猫猫切到护卫模式护着你喵~"
            await self._dispatch_goal_safe({"action_type": "chat", "message": clean_say})
            self._record_outbound_say(clean_say, self._now())
            self.layer1_routed_count += 1
            self._evade_backoff_active = False
            self._last_reason = "chat_intent:guard_player"
            self._append_recent_turn(
                trigger="player_chat",
                input_summary=input_summary,
                say=clean_say,
                action="guard",
                reason=self._last_reason,
            )
            self._record_turn_recap(chat_batch=chat_batch, clean_say=clean_say)
            await self._push_status_safe()
            return "handled", None

        return (
            "escalate",
            {
                "template": _MC_CHAT_INTENT_TEMPLATE,
                "chat_intent": intent,
                "confidence": round(intent_conf, 3),
            },
        )

    def _build_generate_payload(
        self,
        *,
        trigger: str,
        snap: Any,
        chat_batch: list[tuple[str, str]],
        event_batch: list[dict[str, Any]],
        routing_hint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "trigger": trigger,
            "session_intent": _sanitize_text(self.plugin.session_intent, max_tokens=40),
            "state": self._state_payload(snap),
            "recent_turns": list(self.recent_turns[-self.config.max_history_turns :]),
        }
        max_chats = max(0, int(getattr(self.config, "max_recent_chats", 3)))
        if max_chats and self._session_chat_highlights:
            payload["recent_chats"] = list(self._session_chat_highlights[-max_chats:])
        if self._active_plan:
            payload["active_plan"] = self._active_plan
        recent_failures = self._recent_failures_summary()
        if recent_failures:
            payload["recent_failures"] = recent_failures
        if chat_batch:
            payload["player_chats"] = [{"player": p, "message": m} for p, m in chat_batch]
        if event_batch:
            payload["events"] = event_batch
        eff_hint = dict(routing_hint) if routing_hint else {}
        if trigger == "cruise" and self._is_underground_stalled(snap):
            if "underground_escape_advice" not in eff_hint:
                self._attach_underground_escape_advice(eff_hint, snap)
            if not eff_hint.get("hint"):
                eff_hint["hint"] = "underground_escape_advice"
        if self._nav.consecutive_explore_count >= 2:
            cur_dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
            alt_parts: list[str] = []
            if cur_dim == "overworld" and self._inventory_count(snap, "wheat_seeds") >= 3:
                alt_parts.append("use farm(mode='auto') near water")
            if (
                self._inventory_count(snap, "wheat") >= 3
                or self._inventory_count(snap, "hay_block") >= 1
            ):
                alt_parts.append("craft bread")
            if any(self._inventory_count(snap, fid) >= 1 for fid in _COOKABLE_RAW_FOODS):
                alt_parts.append("smelt raw meat")
            if cur_dim == "overworld" and self._compute_progression_stage(snap) == "stone":
                alt_parts.append("mine(mode='staircase', target_y=16) for iron_ore")
            has_dim_camp = any(
                (normalize_dimension(wp.get("dimension") or "overworld") or "overworld") == cur_dim
                and (
                    self._unscope_waypoint_name(k) in {"home", "workbench", "furnace", "farm"}
                    or k == "chest"
                    or k.startswith("chest_")
                )
                for k, wp in self._waypoints.items()
                if isinstance(wp, dict)
            )
            if has_dim_camp:
                alt_parts.append("return to camp waypoints")
            default_alt = (
                "batch-hunt (count=3..4) or mine/craft"
                if cur_dim == "overworld"
                else "mine/attack/craft or return via portal"
            )
            alt_str = "; ".join(alt_parts) if alt_parts else default_alt
            eff_hint["explore_loop_advice"] = (
                f"Already ran explore {self._nav.consecutive_explore_count} times in a row; "
                f"STOP looping explore and switch action: {alt_str}."
            )
        last_turn_outcome = (
            str(self.recent_turns[-1].get("outcome") or "") if self.recent_turns else ""
        )
        if (
            self._shelter.last_shelter_fail_reason == "unsafe_shelter_ground"
            or "unsafe_shelter_ground" in last_turn_outcome
        ) and not self._is_sheltered(snap):
            eff_hint["shelter_recovery_advice"] = (
                "Previous shelter failed with unsafe_shelter_ground; move 4-10 blocks onto dry "
                "solid terrain (or under tree/roof cover) and retry shelter, or sleep if a bed "
                "is available."
            )
        if self._has_phantom_threat(snap) and not self._is_sheltered(snap):
            eff_hint["phantom_advice"] = (
                "Overhead phantom detected; evade cannot outrun aerial phantoms in open sky — "
                "immediately take cover with shelter or sleep."
            )
        if self._camp.recent_temp_station:
            eff_hint["temp_station_advice"] = (
                f"Temporary field station ({self._camp.recent_temp_station}) used far from camp; "
                "call interact(mode='reclaim_station', item_name="
                f"'{self._camp.recent_temp_station}') before leaving."
            )
        if eff_hint:
            payload["routing_hint"] = eff_hint
        return payload

    async def _handle_unavailable(
        self,
        *,
        chat_batch: list[tuple[str, str]],
        snap: Any,
        speaking_player: str,
        reason: str,
    ) -> None:
        if chat_batch:
            await self._run_local_fallback(
                chat_batch, snap=snap, speaking_player=speaking_player, reason=reason
            )
        else:
            self._last_reason = _sanitize_text(reason, max_tokens=20)
            await self._push_status_safe()
