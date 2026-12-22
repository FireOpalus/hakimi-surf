"""Layer 1 cruise/chat gate routing and Layer 2 payload builder for `McPlayBrain`."""

from __future__ import annotations

import logging
from typing import Any, Literal

from hakimi_plugin_sdk import PluginRpcError
from hakimi_plugin_sdk.protocol import ScreenDecisionResult, parse_screen_decision_result

from .play_brain_fastpaths import _PlayBrainFastPathsMixin
from .play_brain_models import (
    _CHAT_DETAIL_HINTS,
    _COOKABLE_RAW_FOODS,
    _MC_CHAT_INTENT_TEMPLATE,
    _MC_CRUISE_GATE_TEMPLATE,
    _PLAYER_NAME_RE,
    _is_transient_ai_error,
    _sanitize_text,
    normalize_dimension,
)
from .play_brain_state import _UNDERGROUND_NAV_FAIL_TOKENS, _PlayBrainStateMixin

log = logging.getLogger("hakimi_plugin_minecraft")


class _PlayBrainCruiseMixin(_PlayBrainStateMixin, _PlayBrainFastPathsMixin):
    """Mixin providing Layer 1 gate screening, cruise/chat routing, and L2 payload building."""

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
                    or bool(self.active_macro_strategy())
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
        if self._self_memories:
            payload["self_memories"] = list(self._self_memories[:5])
        macro_strategy = self.active_macro_strategy()
        if macro_strategy:
            payload["macro_strategy"] = macro_strategy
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


__all__ = ["_UNDERGROUND_NAV_FAIL_TOKENS", "_PlayBrainCruiseMixin"]
