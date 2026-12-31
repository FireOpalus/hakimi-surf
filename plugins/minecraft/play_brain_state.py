"""Snapshot predicates, progression tier, state payload, and failure trackers for `McPlayBrain`."""

from __future__ import annotations

import math
from typing import Any

from .play_brain_models import (
    _AERIAL_HOSTILE_MOBS,
    _ALL_SAFE_FOODS,
    _COOKABLE_RAW_FOODS,
    _READY_SAFE_FOODS,
    _is_creeper_guard_blocker,
    _is_immediate_hostile,
    _parse_nearby_entity,
    _sanitize_text,
    normalize_dimension,
    normalize_item_alias,
    sanitize_macro_strategy,
)

_UNDERGROUND_NAV_FAIL_TOKENS = (
    "interrupted",
    "path_stuck",
    "no_path",
    "unsafe_mining_direction",
    "staircase_stalled",
    "failed",
    "no_movement_progress",
    "relay_stalled",
    "blocked",
    "unreachable",
    "timeout",
    "stuck",
)


class _PlayBrainStateMixin:
    """Mixin providing state serialization, survival predicates, and failure/stall trackers."""

    def set_macro_strategy(self, raw: Any, *, now: float | None = None) -> dict[str, Any] | None:
        """Store a raw strategy payload locally and return its sanitized active view (or None)."""
        self._macro_strategy_raw = raw if isinstance(raw, (dict, str)) else None
        cur_now = float(self.plugin.clock()) if now is None else float(now)
        self._macro_strategy_fetched = True
        self._macro_strategy_fetched_at = cur_now
        return self.active_macro_strategy(now=cur_now)

    def active_macro_strategy(self, *, now: float | None = None) -> dict[str, Any] | None:
        """Return the compact, sanitized, non-expired `macro_strategy` block or None."""
        if self._macro_strategy_raw is None:
            return None
        cur_now = float(self.plugin.clock()) if now is None else float(now)
        return sanitize_macro_strategy(self._macro_strategy_raw, now=cur_now)

    @staticmethod
    def _is_sheltered(snap: Any) -> bool:
        if getattr(snap, "in_shelter", None) is not None:
            return snap.in_shelter is True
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
        counts = getattr(snap, "inventory_counts", None)
        if isinstance(counts, dict):
            return counts.get(target, 0)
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
        owned: set[str] = set(getattr(snap, "inventory_counts", None) or {})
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
        if self._objective.phase != "idle" or self._objective.stalled or self._objective.recovering:
            payload["survival_task"] = self._objective.summary(snap, self.plugin.clock())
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
        if getattr(snap, "sheltered_bed_pos", None):
            payload["sheltered_bed_pos"] = self._coerce_waypoint_pos(snap.sheltered_bed_pos)
        if getattr(snap, "inside_home", False):
            payload["inside_home"] = True
        if getattr(snap, "ripe_crops", None) is not None:
            payload["ripe_crops"] = list(snap.ripe_crops)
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

    @staticmethod
    def _receipt_ok(res: dict[str, Any] | None) -> bool:
        return (
            isinstance(res, dict)
            and res.get("ok") is True
            and res.get("accepted", True) is True
            and res.get("outcome", "completed") == "completed"
            and not res.get("partial")
            and not res.get("interrupted")
        )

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
            if not key.startswith(("goto:", "explore:", "mine:")):
                continue
            reason_part = key.split(":", 1)[1].lower()
            if any(tok in reason_part for tok in _UNDERGROUND_NAV_FAIL_TOKENS):
                total += cnt
        return total

    def _is_underground_overworld(self, snap: Any) -> bool:
        dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        if dim != "overworld":
            return False
        if self._is_sheltered(snap) or getattr(snap, "inside_home", False):
            return False
        return getattr(snap, "sky_exposed", None) is False

    def _is_underground_stalled(self, snap: Any, now: float | None = None) -> bool:
        if not self._is_underground_overworld(snap):
            return False
        return self._count_recent_underground_nav_failures(now) >= 2 or any(
            b.failures >= 2 and b.key.startswith(("mine:staircase:up", "goto:", "explore"))
            for b in self._objective.local(snap, self.plugin.clock())
        )

    def _attach_underground_escape_advice(self, hint_payload: dict[str, Any], snap: Any) -> None:
        if self._objective.blocked("mine:staircase:up", snap, self.plugin.clock()):
            hint_payload["underground_escape_advice"] = (
                "No verified ascent twice here. Use the saved cave entry or move to a different "
                "safe location before retrying. Avoid digging another staircase here."
            )
            return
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


__all__ = ["_UNDERGROUND_NAV_FAIL_TOKENS", "_PlayBrainStateMixin"]
