"""Zero-token GatekeeperWorker and Just-In-Time JITExecutor for scheduled intents."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .budget_policy import paid_lane_available
from .config import Settings
from .life_engine_config import LifeEngineConfig, _day_bounds, _facade_attr, _zone, log
from .life_workers import ActionWorkers
from .modules.actions import ActionCall, GateDecision, Outcome, reject_reason
from .social import is_verified_owner_scope
from .work_usage import model_work
from .world_state import PrivateEventScope

if TYPE_CHECKING:
    from .life_engine import LifeEngine


class GatekeeperWorker:
    """Zero-Token pure Python hard gates for scheduled_intents (60s cadence)."""

    def __init__(
        self,
        service: Any,
        engine: LifeEngine,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.service = service
        self.s: Settings = service.s
        self.store = service.store
        self.engine = engine
        self.clock = clock
        self.workers = _facade_attr("ActionWorkers", ActionWorkers)(engine, self._evaluate_ticket)

    @property
    def config(self) -> LifeEngineConfig:
        return self.engine.config

    async def _expire_stale(self, now: float) -> int:
        async with self.store.transaction():
            cur = await self.store.db.execute(
                "UPDATE scheduled_intents SET status='expired', result_reason='ttl_expired', "
                "updated_at=? "
                "WHERE status='pending' AND expire_at<=?",
                (now, now),
            )
            return int(cur.rowcount or 0)

    def _is_owner_scope(self, scope: str) -> bool:
        if not scope:
            return False
        selected = getattr(self.service, "proactive", None)
        owner_check = _facade_attr("is_verified_owner_scope", is_verified_owner_scope)
        return bool(
            owner_check(scope, self.s) or (selected is not None and selected.external_scope(scope))
        )

    def quota_for(self, spec, scope):
        owner = self._is_owner_scope(scope)
        return next((rule for rule in spec.quota_rules() if not rule.owner_only or owner), None)

    def is_unlimited(self, spec, rule, cfg):
        if not rule.unlimited_option:
            return False
        options = self.engine.options_for(spec, cfg)
        return getattr(options, rule.unlimited_option)

    async def daily_usage(self, now: float, cfg: LifeEngineConfig) -> dict[str, int]:
        async with self.store.lock:
            usage, _ = await self._usage_tx(now, cfg)
            return usage

    async def _usage_breakdown_tx(self, now, cfg):
        """Caller owns the SQLite lock. Returns (usage, total_held, audience_buckets)."""
        start, end = _facade_attr("_day_bounds", _day_bounds)(now, self.s.bot_timezone)
        catalog = self.engine.catalog
        usage = {
            q.counter: 0
            for spec in catalog.actions.values()
            for q in spec.quota_rules()
            if q.counter
        }
        usage.update(total=0, counted=0)
        reserved = 0
        buckets = {
            "owner_settled": 0,
            "owner_held": 0,
            "group_settled": 0,
            "group_held": 0,
            "other_settled": 0,
            "other_held": 0,
        }
        rows = await self.store.all(
            "SELECT action_name,target_module,action_type,target_scope,COUNT(*) AS n,"
            "SUM(status='executing') AS held FROM scheduled_intents "
            "WHERE status IN ('executing','done','uncertain') "
            "AND COALESCE(claimed_at,updated_at)>=? AND COALESCE(claimed_at,updated_at)<? "
            "GROUP BY action_name,target_module,action_type,target_scope",
            (start, end),
        )
        for row in rows:
            name = row["action_name"] or catalog.old_name(row)
            spec = catalog.get(name)
            held_n = int(row["held"] or 0)
            settled = int(row["n"] or 0) - held_n
            scope = str(row["target_scope"] or "")
            if not spec:
                # Preserve historical deliveries from actions no longer registered.
                if scope:
                    usage["total"] += settled
                    usage["counted"] += settled
                    reserved += held_n
                    if self._is_owner_scope(scope):
                        buckets["owner_settled"] += settled
                        buckets["owner_held"] += held_n
                    else:
                        buckets["group_settled"] += settled
                        buckets["group_held"] += held_n
                continue
            rule = self.quota_for(spec, scope)
            if rule is None:
                continue
            usage["total"] += settled
            if rule.counter:
                usage[rule.counter] += settled
            if not self.is_unlimited(spec, rule, cfg):
                usage["counted"] += settled
                reserved += held_n
                if spec.social:
                    if self._is_owner_scope(scope):
                        buckets["owner_settled"] += settled
                        buckets["owner_held"] += held_n
                    else:
                        buckets["group_settled"] += settled
                        buckets["group_held"] += held_n
                else:
                    buckets["other_settled"] += settled
                    buckets["other_held"] += held_n
        return usage, reserved, buckets

    async def _usage_tx(self, now, cfg):
        """Caller owns the SQLite lock. Settled usage and live reservations share a snapshot."""
        usage, reserved, _ = await self._usage_breakdown_tx(now, cfg)
        return usage, reserved

    def _audience_quota_counts(
        self,
        spec,
        scope: str,
        cfg: LifeEngineConfig,
        usage: dict[str, int],
        reserved: int,
        buckets: dict[str, int],
    ) -> tuple[int, int, int]:
        """Return (settled, held, limit) for (spec, scope) with decoupled Owner/Group budgets."""
        owner_cap = cfg.max_owner_proactive_per_day
        group_cap = cfg.max_group_proactive_per_day
        if owner_cap is None and group_cap is None:
            return usage["counted"], reserved, cfg.max_proactive_per_day
        is_owner = bool(spec.social and self._is_owner_scope(scope))
        is_group = bool(spec.social and not is_owner)
        if is_owner:
            if owner_cap is not None:
                return buckets["owner_settled"], buckets["owner_held"], owner_cap
            # Group has its own dedicated budget; Owner shares only non-group pool.
            return (
                buckets["owner_settled"] + buckets["other_settled"],
                buckets["owner_held"] + buckets["other_held"],
                cfg.max_proactive_per_day,
            )
        if is_group:
            if group_cap is not None:
                return buckets["group_settled"], buckets["group_held"], group_cap
            # Owner has its own dedicated budget; Group shares only non-owner pool.
            return (
                buckets["group_settled"] + buckets["other_settled"],
                buckets["group_held"] + buckets["other_held"],
                cfg.max_proactive_per_day,
            )
        # Non-social metered actions share the general pool minus decoupled social buckets.
        settled = buckets["other_settled"]
        held = buckets["other_held"]
        if owner_cap is None:
            settled += buckets["owner_settled"]
            held += buckets["owner_held"]
        if group_cap is None:
            settled += buckets["group_settled"]
            held += buckets["group_held"]
        return settled, held, cfg.max_proactive_per_day

    async def daily_limit_allows(
        self, action: str, scope: str, now: float, cfg: LifeEngineConfig, *, settled_only=False
    ) -> bool:
        spec = self.engine.catalog.get(action)
        if spec is None:
            raise KeyError(action)
        rule = self.quota_for(spec, scope)
        if rule is None or self.is_unlimited(spec, rule, cfg):
            return True
        async with self.store.lock:
            usage, reserved, buckets = await self._usage_breakdown_tx(now, cfg)
        settled, held, limit = self._audience_quota_counts(
            spec, scope, cfg, usage, reserved, buckets
        )
        return settled + (0 if settled_only else held) < limit

    async def quota_gate_tx(self, ticket, now):
        try:
            spec, _ = self.engine.resolve(ticket)
        except ValueError as exc:
            return GateDecision(reject_reason(exc))
        cfg = self.config
        rule = self.quota_for(spec, ticket["target_scope"])
        if rule is None or self.is_unlimited(spec, rule, cfg):
            return GateDecision()
        usage, reserved, buckets = await self._usage_breakdown_tx(now, cfg)
        settled, held, limit = self._audience_quota_counts(
            spec, ticket["target_scope"], cfg, usage, reserved, buckets
        )
        if settled >= limit:
            return GateDecision("daily_proactive_limit")
        if settled + held >= limit:
            # A running action may yet be proven unsent and release its reservation.
            return GateDecision("daily_capacity_reserved", delay=60)
        return GateDecision()

    async def _evaluate_ticket(
        self,
        ticket: dict[str, Any],
        now: float,
        cfg: LifeEngineConfig,
    ) -> str:
        ws = self.service.world_state
        intent_id = ticket["id"]
        local_dt = datetime.fromtimestamp(now, _facade_attr("_zone", _zone)(self.s.bot_timezone))

        async def reject(reason):
            await ws.mark_intent(intent_id, "gated_skip", reason=reason, now=now)
            return "gated_skip"

        async def defer(reason, seconds):
            if now + seconds >= ticket["expire_at"]:
                return await reject(reason)
            await ws.mark_intent(
                intent_id, "pending", reason=reason, now=now, retry_at=now + seconds
            )
            return "deferred"

        await self.engine.compare_shadow(ticket)
        if ticket.get("origin") == "resonance" and not cfg.resonance_enabled:
            return await reject("resonance_disabled")
        try:
            spec, _ = self.engine.resolve(ticket)
        except ValueError as exc:
            return await reject(reject_reason(exc))
        if not spec.background_sensor and self.store.runtime.is_resting(now):
            return await reject("sleeping")
        if spec.social and cfg.quiet(local_dt):
            return await reject("quiet_hours")
        if not spec.background_sensor and spec.window != "closing":
            if nap_end := self.store.runtime.day_rest_end(now):
                return await defer("day_rest", nap_end - now)
        if spec.window == "closing" and not self.engine.closing_due(now):
            return await reject("outside_digest_window")
        if (
            not spec.background_sensor
            and not spec.interrupts_focus
            and ws.proactive_suspended()
            and self.engine.catalog.owners[spec.name] != ws.current.current_module
        ):
            try:
                evidence = await self.engine.evidence(ticket) if spec.social else {}
            except ValueError:
                return await reject("private_event_scope")
            if evidence.get("source_module") != ws.current.current_module:
                remaining = ticket["expire_at"] - now
                if remaining <= 120:
                    return await reject("attention_lock")
                return await defer("attention_lock", min(900, max(60, remaining * 0.5)))
        if spec.budget_lane is not None and not (
            spec.reuses_paid_work and await spec.reuses_paid_work(now)
        ):
            budget = await self.store.budget_status()
            paid_lane_fn = _facade_attr("paid_lane_available", paid_lane_available)
            if not paid_lane_fn(budget, spec.budget_lane):
                return await reject("budget_limit")
        if not await self.daily_limit_allows(
            spec.name, ticket["target_scope"], now, cfg, settled_only=True
        ):
            return await reject("daily_proactive_limit")
        if reason := spec.unavailable():
            return await defer(reason, 120)

        decision = (
            await spec.preflight(ticket, now, self.engine.options_for(spec, cfg))
            if spec.preflight
            else GateDecision()
        )
        if decision.reason:
            if decision.delay:
                return await defer(decision.reason, decision.delay)
            return await reject(decision.reason)
        desktop_hint = decision.desktop_hint
        res = await self.engine.jit.execute(ticket, desktop_context_hint=desktop_hint, now=now)
        return str(res.get("status", "done"))

    async def tick(self, now: float | None = None, *, wait=True) -> dict[str, Any]:
        ts = self.clock() if now is None else now
        expired = await self._expire_stale(ts)
        cfg = self.config
        if not cfg.enabled:
            return {"status": "disabled", "expired": expired, "checked": 0, "executed": 0}

        due = await self.service.world_state.list_due_intents(
            now=ts, limit=20, distinct_lanes=not wait
        )
        if not due:
            return {"status": "idle", "expired": expired, "checked": 0, "executed": 0}

        results = await self.workers.dispatch(due, ts, wait=wait)
        return {
            "status": "ok",
            "expired": expired,
            "checked": len(due),
            "executed": results.get("done", 0) + results.get("uncertain", 0),
            "outcomes": results,
        }


class JITExecutor:
    """Just-In-Time context assembly, Tier-1 generation, and safe at-most-once delivery."""

    def __init__(
        self,
        service: Any,
        engine: LifeEngine,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.service = service
        self.s: Settings = service.s
        self.store = service.store
        self.engine = engine
        self.clock = clock

    async def execute(
        self,
        ticket: dict[str, Any],
        *,
        desktop_context_hint: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = self.clock() if now is None else now
        ws = self.service.world_state
        intent_id = ticket["id"]
        ticket = await ws.claim(
            intent_id, ts, quota_gate=lambda row: self.engine.gatekeeper.quota_gate_tx(row, ts)
        )
        if ticket is None:
            return {"status": "not_claimed"}
        if ticket["status"] != "executing":
            return {
                "status": "deferred" if ticket["status"] == "pending" else ticket["status"],
                "reason": ticket["result_reason"],
            }
        try:
            spec, args = self.engine.resolve(ticket)
        except ValueError as exc:
            result = Outcome("gated_skip", reject_reason(exc))
        else:
            entered_handler = False
            try:
                evidence = await self.engine.evidence(ticket)

                def still_allowed() -> bool:
                    current = max(ts, self.clock())
                    local = datetime.fromtimestamp(
                        current, _facade_attr("_zone", _zone)(self.s.bot_timezone)
                    )
                    return (
                        self.engine.config.enabled
                        and (
                            ticket.get("origin") != "resonance"
                            or self.engine.config.resonance_enabled
                        )
                        and not self.engine.catalog.inactive_reason(
                            self.engine.catalog.owners[spec.name]
                        )
                        and not (
                            ticket.get("source_module")
                            and self.service.modules.get(ticket["source_module"])
                            and self.service.modules.inactive_reason(ticket["source_module"])
                        )
                        and (spec.window != "closing" or self.engine.closing_due(current))
                        and (
                            spec.background_sensor
                            or (
                                not (spec.social and self.engine.config.quiet(local))
                                and not self.store.runtime.is_resting(current)
                                and (
                                    spec.window == "closing"
                                    or not self.store.runtime.day_rest_end(current)
                                )
                            )
                        )
                        and self.engine.config.action_modes.get(spec.name) != "off"
                        and (
                            not spec.social
                            or (
                                self.service.modules.normalize_recipient(ticket["target_scope"])
                                == ticket["target_scope"]
                                and self.service.modules.permits_recipient(
                                    ticket["target_scope"], self.engine.config
                                )
                            )
                        )
                        and current < ticket["expire_at"]
                    )

                if still_allowed() and await ws.start_handler(intent_id) and still_allowed():
                    entered_handler = True
                    with _facade_attr("model_work", model_work)(spec.name, intent_id):
                        async with ws.experience.chatting() if spec.social else nullcontext():
                            result = await spec.run(
                                ActionCall(
                                    ticket, args, ts, evidence, desktop_context_hint, still_allowed
                                )
                            )
                else:
                    result = Outcome("gated_skip", "action_no_longer_eligible")
            except PrivateEventScope:
                result = Outcome("gated_skip", "private_event_scope")
            except asyncio.CancelledError:
                end = self.clock()
                status = (
                    "uncertain"
                    if entered_handler
                    else ("pending" if end < ticket["expire_at"] else "expired")
                )
                await asyncio.shield(
                    ws.mark_intent(
                        intent_id,
                        status,
                        expected="executing",
                        reason="interrupted" if entered_handler else "interrupted_before_dispatch",
                        now=end,
                    )
                )
                raise
            except Exception:
                _facade_attr("log", log).warning("event=life_action_failed action=%s", spec.name)
                result = (
                    Outcome("uncertain", "handler_interrupted")
                    if entered_handler
                    else Outcome("not_dispatched", "preparation_interrupted")
                )
        end = self.clock()
        status = result.status
        retry_at = None
        if status == "not_dispatched":
            retry_at = end + 120 if end + 120 < ticket["expire_at"] else None
            status = "pending" if retry_at else "expired"
        await ws.mark_intent(
            intent_id,
            status,
            expected="executing",
            reason=result.reason,
            retry_at=retry_at,
            now=end,
        )
        return {
            "status": "deferred" if status == "pending" else status,
            "reason": result.reason,
            **result.details,
        }
