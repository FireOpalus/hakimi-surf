"""LifeBlockPlanner: waking-day itinerary lifecycle, preflight gating, and plan acquisition."""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .automation_staging import REVISION_SLOTS, consume_tx
from .budget_policy import PROACTIVE_LANE, paid_lane_available
from .config import Settings
from .gemini import WireLifePlan
from .life_agenda import PUBLIC_PLAN_MOODS, agenda_day, agenda_items
from .life_defaults import fallback_plan
from .life_engine_config import (
    ACTIVE_SESSION_EVENT_COOLDOWN_SECONDS,
    ACTIVE_SESSION_REVIEW_SECONDS,
    LifeEngineConfig,
    _AcquiredPlan,
    _facade_attr,
    _PlanPreflight,
    _PlanSnapshot,
    _zone,
)
from .life_engine_planner_commit import _PlannerCommitMixin
from .life_engine_planner_context import _PlannerContextMixin
from .planning_journal import PlannerJournal
from .thinking_policy import preferences as model_preferences
from .thinking_policy import supported_level
from .work_usage import model_work
from .world_state import MilestoneEvent

if TYPE_CHECKING:
    from .life_engine import LifeEngine


class LifeBlockPlanner(_PlannerContextMixin, _PlannerCommitMixin):
    """Write one waking-day itinerary and revisit it on events or periodic reviews."""

    def __init__(
        self,
        service: Any,
        engine: LifeEngine,
        *,
        clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ) -> None:
        self.service = service
        self.s: Settings = service.s
        self.store = service.store
        self.engine = engine
        self.clock = clock
        self.rng = rng or random.SystemRandom()
        self.journal = _facade_attr("PlannerJournal", PlannerJournal)(self.store)
        self.ledger = getattr(service, "event_ledger", None)
        if self.ledger is not None:
            self.ledger.set_due_listener(self._on_ledger_due)
        self.next_plan_at: float = 0.0
        self.last_plan_at: float = 0.0
        self.last_plan_source: str = "none"

    async def _on_ledger_due(self, due_at: float) -> None:
        now = self.clock()
        if not self.planning_enabled or self.store.runtime.is_resting(due_at):
            return
        wake = max(now + 1.0, due_at)
        if not self.journal.ready:
            await self.journal.initialize(
                now, initial_interval=self.config.planner_min_minutes * 60
            )
        await self.journal.signal(wake)
        if self.next_plan_at <= 0 or wake < self.next_plan_at:
            self.next_plan_at = wake
        self.engine.wakeup.set()

    async def request_replan(self, *, delay_seconds: float = 35.0) -> bool:
        """Schedule an early revision plan after an explicit external/owner trigger."""
        now = self.clock()
        if not self.planning_enabled or self.store.runtime.is_resting(now):
            return False
        delay = max(1.0, min(300.0, float(delay_seconds)))
        wake = now + delay
        if not self.journal.ready:
            await self.journal.initialize(
                now, initial_interval=self.config.planner_min_minutes * 60
            )
        await self.journal.signal(wake)
        if self.next_plan_at <= 0 or wake < self.next_plan_at:
            self.next_plan_at = wake
        self.engine.wakeup.set()
        return True

    @property
    def config(self) -> LifeEngineConfig:
        return self.engine.config

    @property
    def planning_enabled(self) -> bool:
        return self.config.enabled and (
            self.store.runtime.rest_hours.day_rest_enabled or bool(self.service.modules.active())
        )

    def _local(self, stamp: float) -> datetime:
        return datetime.fromtimestamp(stamp, _facade_attr("_zone", _zone)(self.s.bot_timezone))

    def calendar(self, day, *, social=False):
        rest = self.store.runtime.rest_hours
        return _facade_attr("agenda_day", agenda_day)(
            day,
            _facade_attr("_zone", _zone)(self.s.bot_timezone),
            rest.rest_hours if rest.enabled else None,
            self.config.quiet_hours if social else None,
        )

    async def sync_wake(self, now, state=None):
        """A saved review clock cannot push the next morning past wake-up."""
        state = state or await self.journal.clock()
        self.next_plan_at = state["next_at"]
        if not self.planning_enabled:
            return False
        today = self.calendar(self._local(now).date())
        seen = await self.journal.morning(today.day.isoformat())
        awake_at = max(now, self.store.runtime.day_rest_end(now))
        due = None if seen else today.morning_due_at(awake_at)
        if due is None:
            tomorrow = self.calendar(today.day + timedelta(days=1))
            due = tomorrow.morning_due_at(awake_at)
        if due is not None:
            self.next_plan_at = min(self.next_plan_at, due)
        return due is not None and due <= now

    def _schedule_sleep_wakeup(self, now: float, cfg: LifeEngineConfig) -> float:
        sleep_min = cfg.sleep_min_minutes * 60.0
        sleep_max = cfg.sleep_max_minutes * 60.0
        raw_wake = now + self.rng.uniform(sleep_min, sleep_max)
        today = self._local(now).date()
        morning_ts = next(
            (
                start
                for d in (today, today + timedelta(days=1))
                for start, _ in self.calendar(d).windows
                if start > now
            ),
            None,
        )
        if morning_ts is not None and morning_ts <= now + sleep_max:
            cap = max(
                morning_ts,
                min(now + sleep_max, morning_ts + self.rng.uniform(0.0, 1800.0)),
            )
            wake_at = max(morning_ts, min(raw_wake, cap))
        else:
            wake_at = raw_wake
        self.next_plan_at = wake_at
        return wake_at

    async def initialize(self):
        state = await self.journal.initialize(
            self.clock(), initial_interval=self.config.planner_min_minutes * 60
        )
        await self.sync_wake(self.clock(), state)
        self.last_plan_at, self.last_plan_source = state["last_at"], state["last_source"]

    async def _preflight_plan_gate(
        self, ts: float, *, automatic: bool
    ) -> tuple[_PlanPreflight | None, dict[str, Any] | None]:
        state = await self.journal.initialize(
            ts, initial_interval=self.config.planner_min_minutes * 60
        )
        day = self._local(ts).date().isoformat()
        cfg = self.config
        ws = self.service.world_state
        morning = await self.sync_wake(ts, state)
        if automatic and ts < self.next_plan_at:
            return None, {
                "status": "not_due",
                "next_plan_at": self.next_plan_at,
                "intents_enqueued": 0,
            }
        if not self.planning_enabled:
            reason = "disabled" if not cfg.enabled else "no_active_modules"
            self.next_plan_at = ts + 1800.0
            await self.journal.pause(day, ts, self.next_plan_at, reason)
            return None, {
                "status": reason,
                "next_plan_at": self.next_plan_at,
                "intents_enqueued": 0,
            }

        await ws.experience.advance(ts)
        if nap_end := self.store.runtime.day_rest_end(ts):
            # An encrypted checkpoint, if any, stays available for the next wake.
            self.next_plan_at = nap_end
            await self.journal.pause(day, ts, nap_end, "day_rest")
            self.last_plan_at, self.last_plan_source = ts, "day_rest"
            return None, {"status": "day_rest", "next_plan_at": nap_end, "intents_enqueued": 0}

        local_dt = self._local(ts)
        calendar = self.calendar(local_dt.date())
        checkpoint = await self.journal.prepared(day) if state["prepared"] else None
        if self.store.runtime.is_resting(ts):
            await self.engine.exit_active_session(ts, reason="sleeping")
            wake_at = self._schedule_sleep_wakeup(ts, cfg)
            self.last_plan_at = ts
            self.last_plan_source = "sleeping"
            await self.journal.pause(day, ts, wake_at, "sleeping")
            await self.sync_wake(ts, {"next_at": wake_at})
            return None, {
                "status": "sleeping",
                "next_plan_at": self.next_plan_at,
                "intents_enqueued": 0,
            }
        return _PlanPreflight(state, day, morning, local_dt, calendar, checkpoint), None

    def _compute_plan_schedule(
        self,
        ts: float,
        *,
        automatic: bool,
        morning: bool,
        state: dict[str, Any],
        snapshot: _PlanSnapshot,
    ) -> tuple[float, bool, bool, str, float, str]:
        cfg = self.config
        current = self.service.world_state.current
        next_at = ts + self.rng.uniform(cfg.planner_min_minutes * 60, cfg.planner_max_minutes * 60)
        if (
            snapshot.next_ledger_due is not None
            and ts < snapshot.next_ledger_due < next_at
            and not self.store.runtime.is_resting(snapshot.next_ledger_due)
        ):
            next_at = max(ts + 5.0, snapshot.next_ledger_due)
        if snapshot.active_session is not None:
            review_sec = _facade_attr(
                "ACTIVE_SESSION_REVIEW_SECONDS", ACTIVE_SESSION_REVIEW_SECONDS
            )
            # Preserve explicit overrides of the legacy facade constant.
            if review_sec == ACTIVE_SESSION_REVIEW_SECONDS:
                review_sec = cfg.active_session_review_minutes * 60
            next_at = min(next_at, ts + review_sec)

        paid_lane_fn = _facade_attr("paid_lane_available", paid_lane_available)
        planner_funded = paid_lane_fn(snapshot.budget, PROACTIVE_LANE)
        public_events = snapshot.planner_payload["unconsumed_events"]
        restless_bored = current.boredom >= 70
        owner_longing_wake = snapshot.preferences.get("owner_longing", 0) >= 65 and bool(
            snapshot.planning_context.get("owner_dm_available")
        )
        quiet = bool(
            automatic
            and not morning
            and not public_events
            and not restless_bored
            and not owner_longing_wake
            and snapshot.active_session is None
            and state["signature"] == snapshot.signature
            and ts < state["explore_at"]
            and planner_funded
        )
        trigger = (
            "morning"
            if morning
            else "manual"
            if not automatic
            else "milestone"
            if public_events
            else "active_session_review"
            if snapshot.active_session is not None
            else "opportunities_changed"
            if state["signature"] != snapshot.signature
            else "unchanged"
            if quiet
            else "exploration"
        )
        explore_at = (
            state["explore_at"]
            if quiet
            else ts + self.rng.uniform(cfg.planner_max_minutes * 120, cfg.planner_max_minutes * 180)
        )
        policy = _facade_attr("model_preferences", model_preferences)(self.s)
        thinking_level = _facade_attr("supported_level", supported_level)(
            policy.primary_model,
            policy.scene_levels.get("world.morning" if morning else "world.revision", "medium"),
        )
        return next_at, planner_funded, quiet, trigger, explore_at, thinking_level

    async def _resume_checkpoint_plan(
        self, checkpoint: tuple[Any, Any], snapshot: _PlanSnapshot
    ) -> _AcquiredPlan:
        row, body = checkpoint
        # The model saw the original snapshot. After a restart its private sources
        # may no longer be present. Older sealed plans lack provenance, so fail closed.
        body = dict(body)
        snapshot.tainted_by_owner_memory = body.pop("_tainted_by_owner_memory", True) is not False
        calendar = self.calendar(date.fromisoformat(row["day"]))
        agenda_rows = snapshot.agenda_rows
        if calendar.day.isoformat() != snapshot.agenda_day_iso:
            agenda_items_fn = _facade_attr("agenda_items", agenda_items)
            async with self.store.lock:
                agenda_rows = await agenda_items_fn(self.store, calendar.day.isoformat())
        return _AcquiredPlan(
            run_id=row["id"],
            scheduled_at=row["started"],
            morning=row["trigger"] == "morning",
            calendar=calendar,
            agenda_rows=agenda_rows,
            plan=WireLifePlan.model_validate(body),
            plan_source=row["source"],
            reasons=json.loads(row["reasons"]),
        )

    async def _pending_automation_tx(self, day, ts, morning):
        bridge = getattr(self.service, "automation_bridge", None)
        if not bridge or not bridge.enabled:
            return None
        if morning:
            return await bridge.pending_tx("world_morning_plan", day, ts)
        for slot in REVISION_SLOTS:
            item = await bridge.pending_tx("world_revision_plan", day, ts, slot=slot)
            if item is not None:
                return item
        return None

    async def _automation_plan(self, ts, run_id, snapshot, reasons, *, morning):
        if not getattr(getattr(self.service, "automation_bridge", None), "enabled", False):
            return None
        async with self.store.transaction():
            item = await self._pending_automation_tx(snapshot.day, ts, morning)
            if not item:
                return None
            plan = item.plan
            acquired = _AcquiredPlan(
                run_id,
                ts,
                morning,
                snapshot.calendar,
                snapshot.agenda_rows,
                plan,
                "automation_bridge",
                reasons,
            )
            valid = []
            for index, intent in enumerate(self._intent_candidates(acquired)):
                try:
                    ticket, reason = self._validate_intent_item(
                        intent,
                        index=index,
                        acquired=acquired,
                        snapshot=snapshot,
                        calendar=snapshot.calendar,
                        applied_at=ts,
                        resolved_mood=plan.mood,
                        modules_reg=self.service.modules,
                    )
                except Exception:
                    ticket, reason = None, "invalid_action"
                if ticket is not None:
                    valid.append(intent)
                else:
                    reasons[reason] = reasons.get(reason, 0) + 1
            edits = self._validate_agenda_changes(
                acquired, calendar=snapshot.calendar, applied_at=ts
            )
            rest = plan.rest_minutes
            if rest and not (
                plan.current_module == "idle"
                and snapshot.preferences["day_rest_available"]
                and self.engine.day_rest_limit(ts) > ts
            ):
                rest = 0
                reasons["day_rest_unavailable"] = 1
            if not valid and not edits and not rest:
                reasons["automation_plan_unusable"] = 1
                return None
            plan = plan.model_copy(
                update={
                    "intents": valid,
                    "rest_minutes": rest,
                    "agenda_changes": [change for change, _ in edits],
                }
            )
            # A restart between validation and ticket creation resumes the same screened plan.
            await self.journal.checkpoint_tx(
                run_id,
                "automation_bridge",
                {**plan.model_dump(), "_tainted_by_owner_memory": False},
                reasons,
            )
            await consume_tx(self.store, item.id)
            return plan

    async def _generate_llm_or_fallback_plan(
        self,
        ts: float,
        *,
        run_id: str,
        morning: bool,
        thinking_level: str,
        planner_funded: bool,
        snapshot: _PlanSnapshot,
    ) -> tuple[WireLifePlan, str, dict[str, int]]:
        plan: WireLifePlan | None = None
        reasons: dict[str, int] = {}
        plan_source = "local_fallback"
        try:
            plan = await self._automation_plan(ts, run_id, snapshot, reasons, morning=morning)
            if plan is not None:
                return plan, "automation_bridge", reasons
        except Exception:
            reasons["automation_plan_unavailable"] = 1
        if planner_funded:
            subject = self.store.vault.digest("life-planner", self.s.namespace)
            try:
                snapshot.planner_payload.update(
                    await self.agenda_context(
                        snapshot.calendar,
                        ts,
                        morning,
                        near_horizon=snapshot.near_horizon,
                        rows=snapshot.agenda_rows,
                    )
                )
                with _facade_attr("model_work", model_work)("world.plan", run_id):
                    raw_plan = await self.service.ai.generate(
                        {
                            k: v
                            for k, v in snapshot.planner_payload.items()
                            if k != "desktop_active_recently"
                        },
                        subject,
                        budget_lane=PROACTIVE_LANE,
                        life_plan=True,
                        morning_thinking=thinking_level if morning else None,
                    )
                plan = WireLifePlan.model_validate_json(raw_plan)
                if plan.agenda_changes:
                    editable = {
                        i["id"]
                        for i in snapshot.planner_payload["today_agenda"]
                        if i["status"] == "pending" and not morning
                    }
                    valid = [edit for edit in plan.agenda_changes if edit.intent_id in editable]
                    if ignored := len(plan.agenda_changes) - len(valid):
                        reasons["agenda_item_unavailable"] = (
                            reasons.get("agenda_item_unavailable", 0) + ignored
                        )
                    plan = plan.model_copy(update={"agenda_changes": valid})
                plan_source = "llm"
            except asyncio.CancelledError:
                raise
            except Exception:
                reasons["model_unavailable_or_invalid"] = 1
        else:
            reasons["planner_budget_closed"] = 1
        if plan is None:
            fallback_fn = _facade_attr("fallback_plan", fallback_plan)
            plan = await fallback_fn(
                self.engine,
                snapshot.planner_payload,
                snapshot.local_dt,
                ts,
                snapshot.offered,
                planner_funded,
            )
        return plan, plan_source, reasons

    async def _acquire_or_generate_plan(
        self,
        ts: float,
        *,
        automatic: bool,
        preflight: _PlanPreflight,
        snapshot: _PlanSnapshot,
    ) -> tuple[_AcquiredPlan | None, dict[str, Any] | None]:
        if preflight.checkpoint:
            return await self._resume_checkpoint_plan(preflight.checkpoint, snapshot), None

        next_at, planner_funded, quiet, trigger, explore_at, thinking_level = (
            self._compute_plan_schedule(
                ts,
                automatic=automatic,
                morning=preflight.morning,
                state=preflight.state,
                snapshot=snapshot,
            )
        )
        run_id = await self.journal.start(
            preflight.day,
            ts,
            trigger=trigger,
            next_at=next_at,
            signature=snapshot.signature,
            explore_at=explore_at,
            events=[ev.id for ev in snapshot.events],
            prior_signal=preflight.state["signal_at"],
            thinking_level=thinking_level,
        )
        if run_id is None:
            await self.sync_wake(ts)
            return None, {
                "status": "not_due",
                "next_plan_at": self.next_plan_at,
                "intents_enqueued": 0,
            }

        can_choose_rest = planner_funded and snapshot.preferences["day_rest_available"]
        idle = quiet or (not snapshot.offered and not can_choose_rest)
        if idle and (not preflight.morning or snapshot.preferences["day_rest_available"]):
            # A revision can move/cancel existing work even if no new action is offered.
            async with self.store.lock:
                item = await self._pending_automation_tx(snapshot.day, ts, preflight.morning)
            idle = not item or (preflight.morning and not item.plan.rest_minutes)
        if idle:
            reason = "unchanged_state" if quiet else "no_available_actions"
            await self.journal.commit(
                self.service.world_state,
                run_id,
                tickets=[],
                candidates=0,
                source="local_idle",
                outcome=reason,
                reasons={reason: 1},
                avoided=planner_funded,
            )
            self.last_plan_at, self.last_plan_source = ts, "local_idle"
            await self.sync_wake(ts)
            return None, {
                "status": "resting",
                "reason": reason,
                "intents_enqueued": 0,
                "next_plan_at": self.next_plan_at,
            }

        plan, plan_source, reasons = await self._generate_llm_or_fallback_plan(
            ts,
            run_id=run_id,
            morning=preflight.morning,
            thinking_level=thinking_level,
            planner_funded=planner_funded,
            snapshot=snapshot,
        )
        if plan_source != "automation_bridge":
            checkpoint = plan.model_dump()
            checkpoint["_tainted_by_owner_memory"] = snapshot.tainted_by_owner_memory
            await self.journal.checkpoint(run_id, plan_source, checkpoint, reasons)
        return (
            _AcquiredPlan(
                run_id=run_id,
                scheduled_at=ts,
                morning=preflight.morning,
                calendar=snapshot.calendar,
                agenda_rows=snapshot.agenda_rows,
                plan=plan,
                plan_source=plan_source,
                reasons=reasons,
            ),
            None,
        )

    async def plan_once(
        self, now: float | None = None, *, automatic: bool = False
    ) -> dict[str, Any]:
        entered = self.clock()
        ts = entered if now is None else now
        preflight, early = await self._preflight_plan_gate(ts, automatic=automatic)
        if early is not None or preflight is None:
            return early or {
                "status": "not_due",
                "next_plan_at": self.next_plan_at,
                "intents_enqueued": 0,
            }

        snapshot = await self._collect_planning_snapshot(ts, preflight)
        acquired, early = await self._acquire_or_generate_plan(
            ts, automatic=automatic, preflight=preflight, snapshot=snapshot
        )
        if early is not None or acquired is None:
            return early or {
                "status": "not_due",
                "next_plan_at": self.next_plan_at,
                "intents_enqueued": 0,
            }

        # Both text fields leave the planner via presence, world state, tickets and
        # the public diary. Apply the same policy to freshly generated and resumed plans.
        if acquired.plan_source == "llm" and snapshot.tainted_by_owner_memory:
            mood = acquired.plan.mood
            safe_plan = acquired.plan.model_copy(
                update={"mood": mood if mood in PUBLIC_PLAN_MOODS else "calm", "mood_longnick": ""}
            )
            acquired = replace(acquired, plan=safe_plan)
        modules_reg = self.service.modules
        resolved_module, resolved_focus, resolved_mood = self._resolve_plan_world_state(
            acquired.plan, snapshot.known_modules, modules_reg
        )
        # Forged IDs were discarded before checkpointing. They are still audit candidates.
        edit_candidates = len(acquired.plan.agenda_changes) + acquired.reasons.get(
            "agenda_item_unavailable", 0
        )
        applied_at = ts + max(0, self.clock() - entered)
        calendar = self.calendar(acquired.calendar.day)
        tickets = self._build_intent_tickets(
            acquired,
            snapshot,
            calendar=calendar,
            applied_at=applied_at,
            resolved_mood=resolved_mood,
            modules_reg=modules_reg,
        )
        edits = self._validate_agenda_changes(acquired, calendar=calendar, applied_at=applied_at)
        return await self._commit_plan_and_effects(
            acquired,
            snapshot,
            tickets=tickets,
            changes=[(change.intent_id, window) for change, window in edits],
            edit_candidates=edit_candidates,
            resolved_module=resolved_module,
            resolved_focus=resolved_focus,
            resolved_mood=resolved_mood,
            calendar=calendar,
            entered=entered,
            ts=ts,
            applied_at=applied_at,
        )

    async def on_milestone_event(self, event: MilestoneEvent) -> str | None:
        result = await self.engine.rules.notify(event, self.clock())
        if (
            self.engine.config.enabled
            and event.importance == "high"
            and not event.consumed
            and not event.payload.get("private_first")
        ):
            now = self.clock()
            await self.journal.initialize(
                now, initial_interval=self.config.planner_min_minutes * 60
            )
            # Coalesce bursts; when already inside an active session of the same module,
            # avoid thrashing the macro planner every 60s on intra-session high events.
            active_session = self.engine.active_session_exit()
            same_active_module = (
                active_session is not None
                and getattr(active_session[0], "module_id", active_session[0])
                == event.source_module
            )
            cooldown = _facade_attr(
                "ACTIVE_SESSION_EVENT_COOLDOWN_SECONDS", ACTIVE_SESSION_EVENT_COOLDOWN_SECONDS
            )
            min_gap = cooldown if same_active_module else 60
            wake = max(now + 5, self.last_plan_at + min_gap)
            await self.journal.signal(wake)
            self.next_plan_at = min(self.next_plan_at or wake, wake)
            self.engine.wakeup.set()
        return result
