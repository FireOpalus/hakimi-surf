"""Plan validation, ticket building, ledger sync, and commit mixin for LifeBlockPlanner."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import ValidationError

from .gemini import WireLifePlan
from .gemini_wire import WireAgendaChange
from .life_agenda import (
    MORNING_INTENT_LIMIT,
    REVISION_INTENT_LIMIT,
    public_action_owners,
    public_agenda_item,
)
from .life_engine_config import (
    GROUP_SCRUBBED_INTENT_NOTE,
    NEAR_HORIZON_SECONDS,
    _AcquiredPlan,
    _facade_attr,
    _has_free_text_arguments,
    _parse_local_due,
    _PlanSnapshot,
)
from .modules.base import sanitize_sensor_text
from .reply_style import trim_complete_text
from .social import RecipientResolver, is_verified_owner_scope
from .world_state import IntentTicketCreate, _check_no_prewritten_speech


class _PlannerCommitMixin:
    """Validate generated plans into intents/agenda edits and commit them with side effects."""

    def _resolve_plan_world_state(
        self, plan: WireLifePlan, known_modules: set[str], modules_reg: Any
    ) -> tuple[str, Literal["LOW", "MEDIUM", "HIGH"], str]:
        sanitize_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)
        resolved_module = sanitize_fn(plan.current_module, self.s, max_tokens=16) or "idle"
        if resolved_module not in known_modules or (
            resolved_module != "idle" and modules_reg.inactive_reason(resolved_module)
        ):
            resolved_module = "idle"
        resolved_focus: Literal["LOW", "MEDIUM", "HIGH"] = plan.focus_level
        if resolved_focus == "HIGH":
            resolved_focus = "MEDIUM"
        resolved_mood = sanitize_fn(plan.mood, self.s, max_tokens=16) or "calm"
        return resolved_module, resolved_focus, resolved_mood

    def _validate_intent_item(
        self,
        item: Any,
        *,
        index: int,
        acquired: _AcquiredPlan,
        snapshot: _PlanSnapshot,
        calendar: Any,
        applied_at: float,
        resolved_mood: str,
        modules_reg: Any,
    ) -> tuple[IntentTicketCreate | None, str | None]:
        raw_note = str(item.intent_note or "").strip()
        if not raw_note:
            return None, "empty_note"
        try:
            _facade_attr("_check_no_prewritten_speech", _check_no_prewritten_speech)(raw_note)
        except ValueError:
            return None, "prewritten_speech"
        bounded_note = _facade_attr("trim_complete_text", trim_complete_text)(raw_note, 120)
        raw_scope = item.target_scope.strip()
        resolver_cls = _facade_attr("RecipientResolver", RecipientResolver)
        resolved_scope = resolver_cls(self.s, modules_reg).normalize(raw_scope) if raw_scope else ""
        if resolved_scope is None:
            return None, "recipient_unavailable"

        catalog = self.engine.catalog
        target_module, action_type = item.target_module, item.action_type
        resolved_action_name = item.action_name
        if item.action_name:
            canon_name = catalog.canonical_name(item.action_name) or item.action_name
            spec = catalog.actions.get(canon_name)
            if not spec:
                return None, "unknown_action"
            target_module = catalog.owners.get(canon_name, "")
            alias = next((a for a in spec.aliases if a[0] == target_module), None)
            action_type = alias[1] if alias else canon_name
            resolved_action_name = canon_name
        try:
            arguments = json.loads(item.arguments_json)
            spec, args = self.engine.resolve(
                {
                    "action_name": resolved_action_name,
                    "origin": "planner",
                    "arguments": arguments,
                    "target_module": target_module,
                    "action_type": action_type,
                    "target_scope": resolved_scope,
                }
            )
        except ValueError:
            return None, "invalid_action"

        if spec.name not in snapshot.offered:
            return None, "unavailable_action"

        owner_check = _facade_attr("is_verified_owner_scope", is_verified_owner_scope)
        is_owner_scope = bool(resolved_scope and owner_check(resolved_scope, self.s))
        if acquired.plan_source == "automation_bridge":
            module = modules_reg.get(catalog.owners[spec.name])
            if (
                spec.owner_only
                or is_owner_scope
                or ("owner_context_only" in getattr(module, "capabilities", ()))
            ):
                return None, "private_action"
            if spec.unavailable():
                return None, "unavailable_action"
        if not is_owner_scope and snapshot.tainted_by_owner_memory:
            if spec.social:
                bounded_note = _facade_attr(
                    "GROUP_SCRUBBED_INTENT_NOTE", GROUP_SCRUBBED_INTENT_NOTE
                )
            if acquired.plan_source == "llm" and _has_free_text_arguments(args):
                return None, "private_action_arguments"

        ttl_sec = max(600.0, min(float(item.ttl_minutes) * 60.0, 6.0 * 3600.0))
        window = self.calendar(calendar.day, social=spec.social).window(
            at=item.at_local_time,
            earliest=acquired.scheduled_at + 1,
            relative=acquired.scheduled_at + max(1, item.delay_minutes) * 60,
            ttl=ttl_sec,
        )
        if not window or window[1] <= applied_at:
            return None, "window_expired"
        execute_after, expire_at = window
        gate_cond = {"allow_desktop_care": True} if item.allow_desktop_care else {}
        # Both social and module tickets can be resumed after a restart.
        gate_cond["private_note"] = (
            snapshot.tainted_by_owner_memory and acquired.plan_source == "llm"
        )
        if (
            acquired.plan_source == "local_fallback"
            and action_type == "group_chat_share"
            and target_module == "bilibili_surf"
        ):
            gate_cond["share_news"] = True
        try:
            ticket = IntentTicketCreate(
                origin="planner",
                dedupe_key=f"plan:{acquired.run_id}:{index}",
                action_name=spec.name,
                arguments=args.model_dump(),
                target_module=target_module,
                target_scope=resolved_scope,
                action_type=action_type,
                execute_after=execute_after,
                expire_at=expire_at,
                mood=resolved_mood,
                gate_condition=gate_cond,
                intent_note=bounded_note,
            )
        except (ValidationError, ValueError):
            return None, "invalid_ticket"
        return ticket, None

    @staticmethod
    def _intent_candidates(acquired: _AcquiredPlan):
        limit = (
            _facade_attr("MORNING_INTENT_LIMIT", MORNING_INTENT_LIMIT)
            if acquired.morning
            else _facade_attr("REVISION_INTENT_LIMIT", REVISION_INTENT_LIMIT)
        )
        if len(acquired.plan.intents) > limit:
            acquired.reasons["round_cap"] = len(acquired.plan.intents) - limit
        return acquired.plan.intents[:limit]

    def _build_intent_tickets(
        self,
        acquired: _AcquiredPlan,
        snapshot: _PlanSnapshot,
        *,
        calendar: Any,
        applied_at: float,
        resolved_mood: str,
        modules_reg: Any,
    ) -> list[IntentTicketCreate]:
        tickets: list[IntentTicketCreate] = []
        for index, item in enumerate(self._intent_candidates(acquired)):
            ticket, skip_reason = self._validate_intent_item(
                item,
                index=index,
                acquired=acquired,
                snapshot=snapshot,
                calendar=calendar,
                applied_at=applied_at,
                resolved_mood=resolved_mood,
                modules_reg=modules_reg,
            )
            if skip_reason is not None:
                acquired.reasons[skip_reason] = acquired.reasons.get(skip_reason, 0) + 1
            elif ticket is not None:
                tickets.append(ticket)
        return tickets

    def _validate_agenda_changes(
        self,
        acquired: _AcquiredPlan,
        *,
        calendar: Any,
        applied_at: float,
    ) -> list[tuple[WireAgendaChange, tuple[float, float] | None]]:
        if not (
            acquired.plan.agenda_changes
            and not acquired.morning
            and acquired.plan_source in {"llm", "automation_bridge"}
        ):
            return []
        public = (
            public_action_owners(self.engine)
            if acquired.plan_source == "automation_bridge"
            else None
        )
        pending = {
            i["id"]: i
            for i in acquired.agenda_rows
            if i["status"] == "pending"
            and i["execute_after"] > applied_at
            and (public is None or public_agenda_item(i, public))
        }
        morning_limit = _facade_attr("MORNING_INTENT_LIMIT", MORNING_INTENT_LIMIT)
        if len(acquired.plan.agenda_changes) > morning_limit:
            acquired.reasons["round_cap"] = (
                acquired.reasons.get("round_cap", 0)
                + len(acquired.plan.agenda_changes)
                - morning_limit
            )
        changes = []
        for change in acquired.plan.agenda_changes[:morning_limit]:
            item = pending.pop(change.intent_id, None)
            if not item:
                acquired.reasons["agenda_item_unavailable"] = (
                    acquired.reasons.get("agenda_item_unavailable", 0) + 1
                )
                continue
            window = None
            if change.operation == "move":
                spec = self.engine.catalog.get(item["action_name"])
                if spec is None:
                    acquired.reasons["unavailable_action"] = (
                        acquired.reasons.get("unavailable_action", 0) + 1
                    )
                    continue
                window = (
                    self.calendar(calendar.day, social=spec.social).window(
                        at=change.at_local_time,
                        earliest=applied_at + 1,
                        relative=0,
                        ttl=item["expire_at"] - item["execute_after"],
                    )
                    if change.at_local_time
                    else None
                )
                if not window:
                    acquired.reasons["invalid_agenda_time"] = (
                        acquired.reasons.get("invalid_agenda_time", 0) + 1
                    )
                    continue
            changes.append((change, window))
        return changes

    async def _sync_plan_ledger(
        self,
        plan: WireLifePlan,
        *,
        plan_source: str,
        morning: bool,
        snapshot: _PlanSnapshot,
        ts: float,
    ) -> None:
        delegated = plan_source == "automation_bridge"
        phase = "morning" if morning else "revision"
        if (plan_source != "llm" and not delegated) or self.ledger is None:
            return
        parse_due_fn = _facade_attr("_parse_local_due", _parse_local_due)
        for post_item in plan.ledger_posts[:4]:
            if not str(post_item.summary or "").strip():
                continue
            vis: Literal["public", "owner_private"] = (
                "public"
                if delegated
                else ("owner_private" if snapshot.tainted_by_owner_memory else post_item.visibility)
            )
            due_ts = parse_due_fn(post_item.due_at_local, snapshot.local_dt, snapshot.zone)
            ttl_sec = max(1, min(int(post_item.ttl_hours), 336)) * 3600.0
            try:
                await self.ledger.post(
                    "automation_bridge" if delegated else "planner",
                    "self_memo",
                    post_item.summary,
                    target_module=post_item.target_module,
                    dedupe_key=(
                        f"{phase}:{snapshot.day}:{post_item.key}"
                        if delegated and post_item.key
                        else post_item.key or None
                    ),
                    due_at=due_ts,
                    ttl_seconds=ttl_sec,
                    visibility=vis,
                    now=ts,
                )
            except ValueError:
                continue
        if delegated:
            return
        for consume_ref in plan.ledger_consumes[:6]:
            await self.ledger.consume(
                consume_ref,
                consumer="planner",
                allow_owner_private=True,
                allowed_sources={"planner", "owner_chat", "qq_owner"},
                now=ts,
            )

    async def _apply_plan_side_effects(
        self,
        plan: WireLifePlan,
        *,
        run_id: str,
        resolved_module: str,
        resolved_focus: Literal["LOW", "MEDIUM", "HIGH"],
        resolved_mood: str,
        calendar: Any,
        applied_at: float,
        ts: float,
    ) -> None:
        longnick_text = str(plan.mood_longnick or "").strip()
        if longnick_text and any(
            start <= applied_at < end
            for start, end in self.calendar(calendar.day, social=True).windows
        ):
            modules_reg = getattr(self.service, "modules", None)
            if modules_reg is not None and hasattr(modules_reg, "apply_presence"):
                await modules_reg.apply_presence(longnick_text, kind="life_block")

        diary = getattr(self.service, "diary", None)
        if diary is not None and hasattr(diary, "world_event"):
            await diary.world_event(
                f"life-block:public:{run_id}",
                resolved_module,
                "life_block",
                f"时段计划 {resolved_module}({resolved_focus}) · 预期心情 {resolved_mood}",
                now=ts,
            )

    async def _commit_plan_and_effects(
        self,
        acquired: _AcquiredPlan,
        snapshot: _PlanSnapshot,
        *,
        tickets: list[IntentTicketCreate],
        changes: list[tuple[str, tuple[float, float] | None]],
        edit_candidates: int,
        resolved_module: str,
        resolved_focus: Literal["LOW", "MEDIUM", "HIGH"],
        resolved_mood: str,
        calendar: Any,
        entered: float,
        ts: float,
        applied_at: float,
    ) -> dict[str, Any]:
        ws = self.service.world_state
        plan = acquired.plan
        outcome = (
            "accepted"
            if tickets
            else "all_filtered"
            if plan.intents or edit_candidates
            else "model_chose_idle"
            if acquired.plan_source == "llm"
            else "local_idle"
        )
        day_rest = None
        if plan.rest_minutes and resolved_module == "idle":
            # A delayed/checkpointed plan cannot backdate rest or restart an expired nap.
            decision_at = ts + max(0, self.clock() - entered)
            end = min(
                self.engine.day_rest_limit(decision_at),
                acquired.scheduled_at + plan.rest_minutes * 60,
            )
            day_rest = (decision_at, end)

        horizon_end = ts + _facade_attr("NEAR_HORIZON_SECONDS", NEAR_HORIZON_SECONDS)
        change_map = dict(changes)
        post_near_has_pending = any(
            ticket.expire_at > ts and ticket.execute_after <= horizon_end for ticket in tickets
        ) or any(
            (
                change_map[item["id"]] is not None
                and change_map[item["id"]][1] > ts
                and change_map[item["id"]][0] <= horizon_end
            )
            if item["id"] in change_map
            else (item["expire_at"] > ts and item["execute_after"] <= horizon_end)
            for item in acquired.agenda_rows
            if item["status"] in ("pending", "executing")
        )
        final_signature = self._opportunity_signature(
            offered=snapshot.offered,
            day_rest_available=snapshot.preferences["day_rest_available"],
            known_modules=snapshot.known_modules,
            planning_context=snapshot.planning_context,
            budget=snapshot.budget,
            ledger_due_digest=snapshot.ledger_due_digest,
            module_fingerprints=snapshot.module_fingerprints,
            near_has_pending=post_near_has_pending,
        )
        active_before_commit = self.engine.active_session_exit() if day_rest else None
        release_mc = bool(
            day_rest
            and active_before_commit is not None
            and getattr(active_before_commit[0], "module_id", active_before_commit[0])
            == "minecraft"
        )
        enqueued_ids = await self.journal.commit(
            ws,
            acquired.run_id,
            tickets=tickets,
            candidates=len(plan.intents) + edit_candidates,
            source=acquired.plan_source,
            outcome=outcome,
            reasons=acquired.reasons,
            avoided=acquired.plan_source == "automation_bridge",
            plan=(resolved_module, resolved_focus, resolved_mood),
            day_rest=day_rest,
            release_mc=release_mc,
            agenda_changes=changes,
            public_actions=(
                public_action_owners(self.engine)
                if changes and acquired.plan_source == "automation_bridge"
                else None
            ),
            applied_at=applied_at,
            final_signature=final_signature,
        )
        if day_rest:
            await ws.refresh()
            if not acquired.reasons.get("day_rest_unavailable") and self.store.runtime.day_rest_end(
                day_rest[0]
            ):
                exited = await self.engine.exit_active_session(
                    applied_at,
                    reason="day_rest",
                    active_session=active_before_commit,
                )
                if release_mc:
                    await ws.experience.release_mc_after_day_rest_exit(applied_at, succeeded=exited)
        await self._sync_plan_ledger(
            plan,
            plan_source=acquired.plan_source,
            morning=acquired.morning,
            snapshot=snapshot,
            ts=ts,
        )
        await self.sync_wake(applied_at)
        await self._apply_plan_side_effects(
            plan,
            run_id=acquired.run_id,
            resolved_module=resolved_module,
            resolved_focus=resolved_focus,
            resolved_mood=resolved_mood,
            calendar=calendar,
            applied_at=applied_at,
            ts=ts,
        )
        self.last_plan_at = ts
        self.last_plan_source = acquired.plan_source
        return {
            "status": "planned",
            "planning_mode": "morning" if acquired.morning else "revision",
            "source": acquired.plan_source,
            "current_module": resolved_module,
            "focus_level": resolved_focus,
            "mood": resolved_mood,
            "intents_enqueued": len(enqueued_ids),
            "intent_ids": enqueued_ids,
            "next_plan_at": self.next_plan_at,
        }
