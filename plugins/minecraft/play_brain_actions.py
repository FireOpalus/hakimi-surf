"""Action dispatch handlers and facade mixin for `McPlayBrain`."""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable
from typing import Any

from hakimi_plugin_sdk import PluginRpcError

from .play_brain_camp import _PLACE_WAYPOINT_MAP
from .play_brain_decision import _PlayBrainDecisionMixin
from .play_brain_goto import (
    _GOTO_RELAY_HANDLER,
    GotoRelayHandler,
    _ActionContext,
    _ActionExecutionResult,
    _PlayBrainGotoMixin,
)
from .play_brain_models import (
    _ATTACKABLE_HOSTILE_MOBS,
    _BLOCK_TYPE_RE,
    _FARM_MODES,
    _HUNTABLE_MOBS,
    _INTERACT_MODES,
    _ITEM_NAME_RE,
    _MINE_MODES,
    _PLAYER_NAME_RE,
    _SMELT_MODES,
    _TARGET_Y_UNSET,
    _sanitize_text,
    normalize_item_alias,
)
from .play_brain_outcomes import _PlayBrainOutcomesMixin

log = logging.getLogger("hakimi_plugin_minecraft")


def _strip_mc_namespace(raw: str) -> str:
    return normalize_item_alias(raw)


class _PlayBrainActionsMixin(
    _PlayBrainGotoMixin,
    _PlayBrainOutcomesMixin,
    _PlayBrainDecisionMixin,
):
    """Mixin providing bridge goal dispatch, action handlers, and Layer 2 decision apply."""

    async def _dispatch_goal_result(self, params: dict[str, Any]) -> dict[str, Any] | None:
        epoch = self._death_epoch
        try:
            res = await self.plugin._call_bridge("mc.dispatch_goal", params)
            if epoch != self._death_epoch:
                return None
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

    async def _handle_action_stay(self, ctx: _ActionContext) -> _ActionExecutionResult:
        # Autonomous waiting must not latch the explicit player stop switch.
        action = "stop" if ctx.player_command else "idle"
        res = await self._dispatch_goal_result({"action_type": action})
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
        if (
            action == "gather"
            and not ctx.player_command
            and block in ("grass_block", "dirt")
            and self._is_night_time(ctx.snap)
        ):
            params["max_distance"] = 4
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
            if ctx.cave_exit and self._objective.cave:
                params.update(escape_only=True, timeout_ms=34500)
                if self._objective.cave.entry:
                    params["exit_hint"] = list(self._objective.cave.entry)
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
            partial_progress=self._has_partial_progress(craft_res, count_keys=("crafted_count",)),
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
        params: dict[str, Any] = {
            "action_type": "acquire",
            "item_name": raw_item,
            "count": acq_count,
        }
        snap = ctx.snap
        if (
            raw_item == "stone_pickaxe"
            and not ctx.player_command
            and not ctx.cave_exit
            and self._local_survival_enabled(snap)
            and not self._has_manual_objective()
            and snap.sky_exposed is True
            and snap.pickaxe_uses == 0
            and snap.inventory_counts.get("oak_sapling")
            and (snap.inventory_counts.get("bone") or snap.inventory_counts.get("bone_meal"))
        ):
            params["grow_wood"] = True
        acq_res = await self._dispatch_goal_result(params)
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
        pending = ctx.snap.pending_smelt
        if (
            pending
            and not ctx.player_command
            and smelt_mode == "smelt"
            and pending.item_name == raw_item
        ):
            params["resume_only"] = True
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

    def _recently_evaded_blaze(self) -> bool:
        # Sightings are timestamped by the plugin, not the relative cruise timer.
        seen = self.plugin._evaded_blaze_at
        # Allow one default node snapshot interval (10s) and a short
        # decision round trip. A successful selection consumes the sighting.
        return seen is not None and 0 <= self.plugin.clock() - seen <= 15

    def _can_reacquire_blaze(self, snap: Any) -> bool:
        return bool(
            self._recently_evaded_blaze()
            and snap.dimension == "the_nether"
            and snap.combat_mode == "evade"
            and "evade_active" not in snap.reflex_modes
            and not self._has_immediate_hostile(snap)
            and not snap.nearby_players
            and (snap.health or 0) >= 16
            and (snap.food or 0) >= 16
            and snap.wearing_gold_armor
            and snap.equipment.get("off_hand") == "shield"
            and snap.equipment.get("chest")
            and any(k.endswith("_sword") for k in snap.inventory_counts or {})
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
        # Ranged evasion can put a visible blaze 26 blocks away, outside the
        # default 16-block search. Reacquire once after a retreat, only for a
        # deliberate, equipped solo hunt. Never initiate combat here.
        if (
            raw_mob == "blaze"
            and attack_params["count"] == 1
            and not ctx.player_command
            and ctx.cur_dim == "the_nether"
            and self._can_reacquire_blaze(self.plugin.snapshot)
        ):
            attack_params["max_distance"] = 32
            self.plugin._evaded_blaze_at = None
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
        sowing = ctx.survival_step and farm_mode == "auto" and raw_crop == "wheat"
        if sowing:
            farm_params.update(radius=16, walk_only=True)
        farm_res = await self._dispatch_goal_result(farm_params)
        action_ok = self._receipt_ok(farm_res)
        partial_progress = self._has_partial_progress(
            farm_res, count_keys=("harvested_count", "planted_count")
        )
        if (
            sowing
            and (action_ok or partial_progress)
            and not (farm_res or {}).get("harvested_count")
        ):
            before = ctx.snap.inventory_counts
            after = self.plugin.snapshot.inventory_counts
            if not (
                farm_res
                and farm_res.get("planted_count")
                and self._extract_pos_tuple(farm_res.get("farm_pos"))
                and before is not None
                and after is not None
                and after.get("wheat_seeds", 0) < before.get("wheat_seeds", 0)
            ):
                return _ActionExecutionResult(outcome_note="farm:unverified", last_res=farm_res)
        waypoints_dirty = False
        if (
            (action_ok or partial_progress)
            and isinstance(farm_res, dict)
            and farm_res.get("farm_pos") is not None
        ):
            farm = self._camp_pos("farm") if ctx.cur_dim == "overworld" else None
            plot = self._extract_pos_tuple(farm_res["farm_pos"])
            distant = ctx.survival_step and farm and plot and math.dist(farm, plot) > 48
            name = "farm_outpost" if distant else "farm"
            waypoints_dirty = self.record_waypoint(
                name, farm_res["farm_pos"], dimension=ctx.cur_dim
            )
        return _ActionExecutionResult(
            action_ok=action_ok,
            partial_progress=partial_progress,
            outcome_note=self._format_farm_outcome(farm_res, farm_mode),
            last_res=farm_res,
            waypoints_dirty=waypoints_dirty,
        )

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
            if action_ok and sleep_res.get("slept") is True:
                _, waypoints_dirty = self._record_slept_bed(
                    sleep_res["bed_pos"], self.plugin.snapshot
                )
            else:
                _, waypoints_dirty = self.record_bed_waypoint(
                    sleep_res["bed_pos"], dimension=ctx.cur_dim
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
        if ctx.chest_pos is not None:
            chest_params["chest_pos"] = [int(v) for v in ctx.chest_pos]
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
            partial_progress=self._has_partial_progress(chest_res, count_keys=("moved_count",)),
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
            if res_reason in ("no_junk_to_drop", "junk_recollected", "no_clear_toss"):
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
        auto_exit = shelter_mode == "exit" and not ctx.player_command
        if auto_exit and self.plugin.just_left_shelter():
            return _ActionExecutionResult(action_ok=True, outcome_note="shelter:already_outside")
        shelter_res = await self._dispatch_goal_result(
            {"action_type": "shelter", "mode": shelter_mode}
        )
        if (
            auto_exit
            and (shelter_res or {}).get("reason") == "not_in_shelter"
            and self.plugin.just_left_shelter()
        ):
            return _ActionExecutionResult(action_ok=True, outcome_note="shelter:already_outside")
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
        params: dict[str, Any] = {"action_type": action}
        if action == "explore" and (
            ctx.cave_exit
            or ctx.snap.in_water
            or ctx.snap.inside_home
            or (ctx.survival_step and self._objective.phase == "food")
        ):
            params.update(walk_only=True, timeout_ms=12000)
        res = await self._dispatch_goal_result(params)
        action_ok = self._receipt_ok(res)
        partial_progress = False
        outcome_note = ""
        if action == "explore" and isinstance(res, dict):
            raw_moved = res.get("moved_blocks")
            has_moved = isinstance(raw_moved, int) and not isinstance(raw_moved, bool)
            if ctx.snap.in_water and (
                self.plugin.snapshot.in_water or res.get("reason") == "still_in_water"
            ):
                action_ok = False
                outcome_note = f"explore:{str(res.get('reason') or 'still_in_water')[:32]}"
            elif action_ok and has_moved:
                outcome_note = f"explored:{raw_moved}m"
            elif (
                (not action_ok)
                and res.get("partial") is True
                and has_moved
                and (raw_moved >= 8 or (res.get("outcome") == "progressed" and raw_moved > 0))
            ):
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


__all__ = [
    "ACTION_HANDLERS",
    "ActionHandler",
    "GotoRelayHandler",
    "_ActionContext",
    "_ActionExecutionResult",
    "_GOTO_RELAY_HANDLER",
    "_PlayBrainActionsMixin",
]
