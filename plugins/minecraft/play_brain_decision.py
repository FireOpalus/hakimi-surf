"""Layer 2 decision application, post-action state machine, and local fallback."""

from __future__ import annotations

import logging
from typing import Any

from .play_brain_goto import _ActionContext, _ActionExecutionResult
from .play_brain_models import (
    _CHAINABLE_ACTIONS,
    _GOTO_RELAY_PLAN_PREFIX,
    _ITEM_NAME_RE,
    _LOCAL_EVADE_KEYWORDS,
    _LOCAL_FOLLOW_KEYWORDS,
    _LOCAL_GREETING_KEYWORDS,
    _LOCAL_GUARD_KEYWORDS,
    _LOCAL_STOP_KEYWORDS,
    _PARTIAL_PROGRESS_REASONS,
    _PLAYER_NAME_RE,
    _SHELTER_BLOCKED_REASONS,
    McBrainDecision,
    _is_threat_interrupt_reason,
    _sanitize_chat_say,
    _sanitize_text,
    normalize_dimension,
    normalize_item_alias,
)
from .play_brain_objectives import goal_key

log = logging.getLogger("hakimi_plugin_minecraft")


def _strip_mc_namespace(raw: str) -> str:
    return normalize_item_alias(raw)


class _PlayBrainDecisionMixin:
    """Mixin providing plan updates, post-action state transitions, decision apply, and fallback."""

    def _update_plan_after_action(
        self,
        *,
        decision: McBrainDecision,
        action: str,
        exec_res: _ActionExecutionResult,
        is_threat_interrupt: bool,
    ) -> None:
        if is_threat_interrupt:
            if not self._active_plan:
                self._active_plan = _sanitize_text(decision.next_goal, max_tokens=25)[:60]
            return
        if action not in ("goto", "none", "observe"):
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
            action == "goto"
            or res_reason_norm in _PARTIAL_PROGRESS_REASONS
            or (last_res or {}).get("outcome") == "progressed"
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
        elif not is_threat_interrupt and (exec_res.action_ok or exec_res.partial_progress):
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
            if action in ("goto", "explore", "mine"):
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
        chest_pos: tuple[float, float, float] | None = None,
        survival_step: bool = False,
        cave_exit: bool = False,
    ) -> None:
        epoch = self._death_epoch
        now = self._now()
        if (
            (
                decision.action == "mine"
                or (
                    decision.action == "gather"
                    and normalize_item_alias(decision.block_type).endswith("_ore")
                )
            )
            and trigger != "player_chat"
            and not survival_step
            and self._local_survival_enabled(snap)
            and not self._has_manual_objective()
        ):
            decision = self._prepare_mining(snap, decision)
        key = goal_key(decision, snap)
        if (
            trigger != "player_chat"
            and not cave_exit
            and not (decision.action == "sleep" and self._is_sheltered(snap))
            and (
                self._objective.blocked(key, snap, self.plugin.clock())
                or self._dry_field_retry(snap, decision)
            )
        ):
            if decision.action == "goto":
                self._goto_relay = None
            self._last_reason = f"stalled_here:{key}"[:60]
            self._chain_next_step = False
            self._recovery_retry_pending = True
            return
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

        if epoch != self._death_epoch or (
            trigger != "player_chat" and "manual_hold" in self.plugin.snapshot.reflex_modes
        ):
            return
        action = decision.action
        live = self.plugin.snapshot
        if action == "attack" and trigger != "player_chat" and self._retreat_in_progress(live):
            # The node cancels background movement when it accepts an attack.
            # A retreat can start while the model is deciding. Let it finish
            # and reassess on the next snapshot without consuming a hunt retry.
            self._last_reason = "attack_deferred_during_retreat"
            self._chain_next_step = False
            if (
                _strip_mc_namespace(decision.target_mob.strip().lower()) == "blaze"
                and decision.count <= 1
                and self._recently_evaded_blaze()
            ):
                self._threat_interrupt_pending = True
                self._last_threat_mob = "blaze"
            return
        cur_dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        ctx = _ActionContext(
            decision=decision,
            snap=snap,
            speaking_player=speaking_player,
            cur_dim=cur_dim,
            chest_pos=chest_pos,
            player_command=trigger == "player_chat",
            cave_exit=cave_exit,
            survival_step=survival_step,
        )
        # Persist only an action key, never the model's raw command, chat or
        # coordinates to replay. After recovery the planner sees the interrupted
        # objective alongside fresh state and may choose a safer alternative.
        if (
            key
            and not survival_step
            and trigger != "player_chat"
            and self._local_survival_enabled(snap)
            and not self._has_manual_objective()
            and not self._objective.recovering
        ):
            task = self._objective
            if task.phase in ("plan", "ready") and not self._survival_urgent(snap):
                task.suspended = ""
            task.phase = "plan"
            task.target = key
            task.count = decision.count
            task.outcome = ""
            self._schedule_progression_save()
        handler = self.ACTION_HANDLERS.get(action)
        exec_res = await handler(self, ctx) if handler is not None else _ActionExecutionResult()

        res_reason_norm = (
            str(exec_res.last_res.get("reason") or "").strip().lower()
            if isinstance(exec_res.last_res, dict)
            else ""
        )
        if epoch != self._death_epoch or not self.plugin.snapshot.connected:
            # A late reply belongs to the previous life/session.
            return
        is_threat_interrupt = (not exec_res.action_ok) and (
            _is_threat_interrupt_reason(res_reason_norm)
            or (exec_res.last_res or {}).get("outcome") == "interrupted"
        )
        if trigger != "player_chat":
            self._observe_task_result(decision, key, snap, exec_res, is_threat_interrupt, cave_exit)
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


__all__ = ["_PlayBrainDecisionMixin"]
