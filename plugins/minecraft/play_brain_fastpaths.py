"""Cruise scheduling, budget/rate checks, and 0-Token fast paths for `McPlayBrain`."""

from __future__ import annotations

from typing import Any

from hakimi_plugin_sdk import PluginRpcError

from .play_brain_models import (
    _EVADE_FAST_MILESTONES,
    _FAST_SURVIVAL_MILESTONES,
    McBrainDecision,
    _is_threat_interrupt_reason,
    normalize_dimension,
)
from .play_brain_objectives import goal_key


class _PlayBrainFastPathsMixin:
    """Mixin providing cruise cadence, rate/budget checks, and 0-Token survival fast paths."""

    def _retreat_in_progress(self, snap: Any, *, urgent_supplies: bool = False) -> bool:
        modes = snap.reflex_modes
        if "evade_active" in modes:
            return True
        if "combat_retreat" not in modes:
            return False
        # The guard controller clears this latch on recovery. In evade mode
        # it can outlive the movement and the threat indefinitely.
        return (
            snap.combat_mode != "evade"
            or ((snap.health or 0) < 12 and not urgent_supplies)
            or self._has_immediate_hostile(snap)
        )

    def _compute_cruise_interval(self, snap: Any, now: float) -> float:
        has_players = bool(snap.nearby_players)
        base_interval = (
            self.config.cruise_interval_seconds
            if has_players
            else self.config.solo_cruise_interval_seconds
        )
        self._prune_calls(now)
        if self._local_survival_enabled(snap) and (
            self._survival_urgent(snap)
            or snap.in_water
            or self._objective.recovering
            or (
                not self._has_manual_objective()
                and not self._is_sheltered(snap)
                and (
                    self._objective.phase not in ("idle", "ready", "plan")
                    or self._is_night_time(snap)
                )
            )
        ):
            return min(base_interval, max(0.05, self.config.survival_step_interval_seconds))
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
            if (
                self._threat_interrupt_pending
                and self._last_threat_mob == "blaze"
                and self._recently_evaded_blaze()
            ):
                # Do not spend the one recheck against the same fleeing
                # snapshot while waiting for a fresh update from the node.
                if self._retreat_in_progress(snap):
                    return base_interval * max(1.0, float(self.config.evade_cruise_multiplier))
                if self._can_reacquire_blaze(snap):
                    return min(base_interval, 2.0)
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
        if self._retreat_in_progress(snap) or reflex & {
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
        from .play_brain_goto import _ActionContext

        decision = McBrainDecision(
            action="goto",
            x=float(target[0]),
            y=float(target[1]),
            z=float(target[2]),
            reason="自动续行分段前往",
        )
        key = goal_key(decision, snap)
        if self._objective.blocked(key, snap, self.plugin.clock()) or self._dry_field_retry(
            snap, decision
        ):
            self._goto_relay = None
            return False
        ctx = _ActionContext(decision=decision, snap=snap, speaking_player="", cur_dim=cur_dim)
        epoch = self._death_epoch
        exec_res = await self._handle_action_goto(ctx)
        if epoch != self._death_epoch:
            self._goto_relay = None
            return True
        res_reason_norm = (
            str(exec_res.last_res.get("reason") or "").strip().lower()
            if isinstance(exec_res.last_res, dict)
            else ""
        )
        is_threat_interrupt = (not exec_res.action_ok) and (
            _is_threat_interrupt_reason(res_reason_norm)
            or (exec_res.last_res or {}).get("outcome") == "interrupted"
        )
        self._observe_task_result(decision, key, snap, exec_res, is_threat_interrupt)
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
        activity = str(getattr(snap, "activity", "") or "").strip()
        is_evade_active = (
            self._evade_backoff_active
            or self._retreat_in_progress(snap)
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
            if res_reason in ("no_junk_to_drop", "junk_recollected", "no_clear_toss"):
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
            # on_milestone already invalidated old RPCs when the event arrived.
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


__all__ = ["_PlayBrainFastPathsMixin"]
