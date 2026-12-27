"""Autonomous LifeEngine: LifeBlockPlanner, zero-Token GatekeeperWorker, and JITExecutor."""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from .budget_policy import PROACTIVE_LANE as PROACTIVE_LANE
from .budget_policy import paid_lane_available as paid_lane_available
from .config import Settings
from .gemini import WireLifePlan as WireLifePlan
from .life_agenda import MORNING_INTENT_LIMIT as MORNING_INTENT_LIMIT
from .life_agenda import REVISION_INTENT_LIMIT as REVISION_INTENT_LIMIT
from .life_agenda import agenda_day as agenda_day
from .life_agenda import agenda_items as agenda_items
from .life_config_compat import LegacyScheduleAccess as LegacyScheduleAccess
from .life_config_compat import import_old_proactive, legacy_view, migrate_flat
from .life_defaults import fallback_plan as fallback_plan
from .life_engine_actions import _LifeEngineActionsMixin
from .life_engine_config import (
    ACTIVE_SESSION_EVENT_COOLDOWN_SECONDS as ACTIVE_SESSION_EVENT_COOLDOWN_SECONDS,
)
from .life_engine_config import ACTIVE_SESSION_REVIEW_SECONDS as ACTIVE_SESSION_REVIEW_SECONDS
from .life_engine_config import DESKTOP_CONTEXT_HINT as DESKTOP_CONTEXT_HINT
from .life_engine_config import GROUP_SCRUBBED_INTENT_NOTE as GROUP_SCRUBBED_INTENT_NOTE
from .life_engine_config import NEAR_HORIZON_SECONDS as NEAR_HORIZON_SECONDS
from .life_engine_config import SESSION_EXIT_COOLDOWN_SECONDS as SESSION_EXIT_COOLDOWN_SECONDS
from .life_engine_config import LifeEngineConfig as LifeEngineConfig
from .life_engine_config import _AcquiredPlan as _AcquiredPlan
from .life_engine_config import _day_bounds as _day_bounds
from .life_engine_config import _normalize_action_modes as _normalize_action_modes
from .life_engine_config import _parse_local_due as _parse_local_due
from .life_engine_config import _PlanPreflight as _PlanPreflight
from .life_engine_config import _PlanSnapshot as _PlanSnapshot
from .life_engine_config import _zone as _zone
from .life_engine_config import log as log
from .life_engine_execution import GatekeeperWorker as GatekeeperWorker
from .life_engine_execution import JITExecutor as JITExecutor
from .life_engine_planner import LifeBlockPlanner as LifeBlockPlanner
from .life_engine_schedule import _LifeEngineScheduleMixin
from .life_rules import RuleDispatcher as RuleDispatcher
from .life_workers import ActionWorkers as ActionWorkers
from .modules.actions import ActionCall as ActionCall
from .modules.actions import ActionCatalog as ActionCatalog
from .modules.actions import GateDecision as GateDecision
from .modules.actions import HourlyAction as HourlyAction
from .modules.actions import Mode as Mode
from .modules.actions import Outcome as Outcome
from .modules.actions import reject_reason as reject_reason
from .modules.base import BaseModule
from .modules.base import sanitize_sensor_text as sanitize_sensor_text
from .planning_journal import PlannerJournal as PlannerJournal
from .proactive_policy import hours_bounds as hours_bounds
from .proactive_policy import minute_of_day as minute_of_day
from .proactive_policy import within_hours as within_hours
from .reply_style import trim_complete_text as trim_complete_text
from .social import RecipientResolver as RecipientResolver
from .social import is_verified_owner_scope as is_verified_owner_scope
from .social import resolve_owner_scope as resolve_owner_scope
from .social_speak import JIT_TRIGGER_MESSAGE as JIT_TRIGGER_MESSAGE
from .thinking_policy import preferences as model_preferences  # noqa: F401
from .thinking_policy import supported_level as supported_level
from .work_usage import model_work as model_work
from .world_experience import MAX_DAY_REST_MINUTES as MAX_DAY_REST_MINUTES
from .world_state import IntentTicketCreate as IntentTicketCreate
from .world_state import MilestoneEvent as MilestoneEvent
from .world_state import PrivateEventScope as PrivateEventScope
from .world_state import _check_no_prewritten_speech as _check_no_prewritten_speech
from .world_state import _sanitize_payload as _sanitize_payload
from .world_state import private_event_for_owner as private_event_for_owner


class LifeEngine(_LifeEngineActionsMixin, _LifeEngineScheduleMixin):
    """Coordinates LifeBlockPlanner, GatekeeperWorker, and JITExecutor with healthcheck safety."""

    def __init__(
        self,
        service: Any,
        *,
        clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ) -> None:
        self.service = service
        self.s: Settings = service.s
        self.store = service.store
        self.clock = clock
        self.rng = rng or random.SystemRandom()
        self.env_config = LifeEngineConfig.from_settings(self.s, service.modules)
        self.config: LifeEngineConfig = self.env_config
        self.overridden: bool = False
        self.initialized: bool = False
        self._running: bool = False
        self._init_lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()
        self._gate_lock = asyncio.Lock()
        self._background: dict[str, asyncio.Task] = {}
        self._session_exit_attempts: dict[str, float] = {}
        self._immediate_gate: bool = False
        self.wakeup = asyncio.Event()
        self.planner = LifeBlockPlanner(service, self, clock=self.clock, rng=self.rng)
        self.gatekeeper = GatekeeperWorker(service, self, clock=self.clock)
        self.jit = JITExecutor(service, self, clock=self.clock)
        self.catalog = service.modules.catalog
        self.rules = RuleDispatcher(self, service.modules)

    def active_session_exit(self) -> tuple[Any, Any] | None:
        active_id = self.service.world_state.current.current_module
        if not active_id or active_id == "idle":
            self._session_exit_attempts.clear()
            return None
        module = self.service.modules.get(active_id)
        exit_action = getattr(module, "session_exit_action", None) if module is not None else None
        if not isinstance(exit_action, str) or not exit_action or module.inactive_reason:
            return None
        spec = self.catalog.actions.get(exit_action)
        if (
            spec is None
            or self.catalog.owners.get(exit_action) != active_id
            or spec.social
            or self.config.action_modes.get(exit_action) == "off"
        ):
            return None
        return (module, spec)

    async def exit_active_session(
        self,
        now: float,
        *,
        reason: str,
        active_session: tuple[Any, Any] | None = None,
    ) -> bool:
        resolved = active_session if active_session is not None else self.active_session_exit()
        if resolved is None:
            return False
        module, spec = resolved
        last_attempt = self._session_exit_attempts.get(module.module_id)
        if last_attempt is not None and now - last_attempt < SESSION_EXIT_COOLDOWN_SECONDS:
            return False
        try:
            args = spec.arguments()
        except (ValidationError, TypeError):
            return False
        self._session_exit_attempts[module.module_id] = now
        call = ActionCall(
            {
                "origin": "timer",
                "action_name": spec.name,
                "target_module": module.module_id,
                "target_scope": "",
                "arguments": args.model_dump(),
                "exit_reason": reason,
            },
            args,
            now,
            still_allowed=lambda: True,
        )
        try:
            outcome = await spec.run(call)
        except Exception:
            log.warning(
                "event=session_exit_failed module=%s action=%s reason=%s",
                module.module_id,
                spec.name,
                reason,
                exc_info=True,
            )
            return False
        return outcome.status == "done"

    async def set_module_enabled(self, module: BaseModule, enabled: bool) -> BaseModule:
        await self.initialize()
        async with self._config_lock:
            async with self.store.transaction():
                # A reconnect can replace the proxy while the request waits for a lock.
                # Mounting reads module_switches under this same store lock, so either
                # we update its registered instance or its mount reads our committed value.
                module = self.service.modules.get(module.module_id) or module
                changed = module.enabled != enabled
                await self.store.db.execute(
                    "INSERT INTO module_switches VALUES (?,?) ON CONFLICT(module_id) "
                    "DO UPDATE SET enabled=excluded.enabled",
                    (module.module_id, int(enabled)),
                )
                if not enabled:
                    names = {
                        n for n, owner in self.catalog.owners.items() if owner == module.module_id
                    }
                    chat_plats = set(getattr(module, "chat_platforms", ()) or ())
                    cur = await self.store.db.execute(
                        "SELECT id, action_name, target_module, source_module, action_type, "
                        "target_scope FROM scheduled_intents WHERE status='pending'"
                    )
                    cancel_ids: list[str] = []
                    for (
                        intent_id,
                        action_name,
                        target_module,
                        source_module,
                        action_type,
                        target_scope,
                    ) in await cur.fetchall():
                        if target_module == module.module_id or source_module == module.module_id:
                            cancel_ids.append(intent_id)
                            continue
                        raw_name = action_name or self.catalog.old_name(
                            {
                                "target_module": target_module,
                                "action_type": action_type,
                                "target_scope": target_scope,
                            }
                        )
                        canon = self.catalog.canonical_name(raw_name) if raw_name else None
                        if canon in names:
                            cancel_ids.append(intent_id)
                            continue
                        if chat_plats and target_scope:
                            scope_str = str(target_scope).strip()
                            if scope_str.startswith(("owner:", "boundowner:")):
                                matched = resolve_owner_scope(
                                    scope_str, self.s, include_inactive=True
                                )
                                target_plat = matched[0] if matched is not None else ""
                            else:
                                target_plat = (
                                    scope_str.partition(":")[0] if ":" in scope_str else ""
                                )
                            if target_plat in chat_plats:
                                cancel_ids.append(intent_id)
                    if cancel_ids:
                        await self.store.db.execute(
                            "UPDATE scheduled_intents SET status='gated_skip',"
                            "result_reason='module_disabled',updated_at=? WHERE status='pending' "
                            "AND id IN (SELECT value FROM json_each(?))",
                            (self.clock(), json.dumps(cancel_ids)),
                        )
                    await self.store.db.execute(
                        "UPDATE world_state SET current_module='idle',focus_level='LOW' "
                        "WHERE singleton=1 AND current_module=?",
                        (module.module_id,),
                    )
            module.enabled = enabled
            try:
                # Publish the committed switch first. A failed planner read followed
                # by a same-value retry would otherwise skip the notification.
                if changed:
                    await module.on_switch(self.service)
                    await self.service.world_state.refresh()
                await self.planner.sync_wake(self.clock())
            finally:
                self.wakeup.set()
            return module

    async def initialize(self) -> None:
        async with self._init_lock:
            if self.initialized:
                return
            async with self.store.transaction():
                for switch in await self.store.all("SELECT module_id,enabled FROM module_switches"):
                    if module := self.service.modules.get(switch["module_id"]):
                        module.enabled = bool(switch["enabled"])
                row = await self.store.one(
                    "SELECT payload FROM admin_config WHERE key='life_engine'"
                )
                legacy = await self.store.one(
                    "SELECT payload FROM admin_config WHERE key='proactive'"
                )
                saved = self.store.vault.open("admin:life_engine", row[0]) if row else {}
                saved = migrate_flat(saved)
                merged = {**self.env_config.model_dump(), **saved}
                env_mods = self.env_config.module_settings
                saved_mods = saved.get("module_settings", {})
                if isinstance(saved_mods, dict):
                    merged["module_settings"] = {
                        mid: (
                            {**env_mods[mid], **saved_mods[mid]}
                            if isinstance(env_mods.get(mid), dict)
                            and isinstance(saved_mods.get(mid), dict)
                            else saved_mods[mid]
                            if mid in saved_mods
                            else env_mods[mid]
                        )
                        for mid in env_mods.keys() | saved_mods.keys()
                    }
                else:
                    merged["module_settings"] = dict(env_mods)
                merged["action_modes"] = self.env_config.action_modes | saved.get(
                    "action_modes", {}
                )
                if legacy:
                    import_old_proactive(
                        self.store.vault.open("admin:proactive", legacy[0]), saved, merged
                    )
                merged["action_modes"] = {
                    name: mode
                    for name, mode in _normalize_action_modes(
                        merged["action_modes"], self.catalog
                    ).items()
                    if name in self.catalog.actions
                }
                self.config = LifeEngineConfig.model_validate(merged)
                self.overridden = bool(row or legacy)
                if legacy:
                    await self.store.db.execute(
                        "INSERT OR REPLACE INTO admin_config VALUES ('life_engine',?)",
                        (self.store.vault.seal("admin:life_engine", self.config.model_dump()),),
                    )
                    await self.store.db.execute("DELETE FROM admin_config WHERE key='proactive'")
            world_state = getattr(self.service, "world_state", None)
            if world_state is not None:
                async with self.store.lock:
                    has_intents_table = await self.store.one(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='scheduled_intents'"
                    )
                if (not has_intents_table or not world_state.experience.ready) and hasattr(
                    world_state, "initialize"
                ):
                    await world_state.initialize()
                if self.planner.ledger is not None:
                    await self.planner.ledger.initialize()
                await self.rules.initialize()
                await self.planner.initialize()
                await self.trim_day_rest(self.clock())
                world_state.subscribe(self.planner.on_milestone_event)
            elif self.planner.next_plan_at <= 0.0:
                self.planner.next_plan_at = self.clock() + 120.0
            self.initialized = True

    async def status(self) -> dict[str, Any]:
        await self.initialize()
        usage = await self.gatekeeper.daily_usage(self.clock(), self.config)
        return {
            "actions": self.catalog.view(self.config.action_modes),
            "config": legacy_view(self.config, self.service.modules),
            "source": "admin" if self.overridden else "env",
            "environment": self.env_config.model_dump(),
            "timezone": self.s.bot_timezone,
            "next_plan_at": self.planner.next_plan_at,
            "next_digest_at": await self.next_digest_at(self.clock()),
            "last_plan_at": self.planner.last_plan_at,
            "last_plan_source": self.planner.last_plan_source,
            "proactive_sent_today": usage["total"],
            "daily_activity_usage": usage,
            "running": self._running,
        }

    async def set_config(self, value: LifeEngineConfig | dict[str, Any] | None) -> dict[str, Any]:
        await self.initialize()
        async with self._config_lock:
            await self.service.world_state.experience.advance(self.clock())
            if value is None:
                async with self.store.transaction():
                    await self.store.db.execute("DELETE FROM admin_config WHERE key='life_engine'")
                self.config = self.env_config
                self.overridden = False
            else:
                cfg = LifeEngineConfig.model_validate(value)
                for module_id in cfg.module_settings:
                    module = self.service.modules.get(module_id)
                    if module is None:
                        if cfg.module_settings[module_id] != self.config.module_settings.get(
                            module_id
                        ):
                            raise ValueError("unknown_module_settings")
                    else:
                        module.scheduling(cfg)
                normalized_modes = _normalize_action_modes(cfg.action_modes, self.catalog)
                for name, mode in normalized_modes.items():
                    spec = self.catalog.actions.get(name)
                    if not spec or (mode in {"legacy", "shadow"} and not spec.aliases):
                        raise ValueError("unsupported_action_mode")
                if normalized_modes != cfg.action_modes:
                    cfg = cfg.model_copy(update={"action_modes": normalized_modes})
                await self.store.runtime.save_config("life_engine", cfg.model_dump())
                self.config = cfg
                self.overridden = True
            await self.trim_day_rest(self.clock())
            await self.planner.sync_wake(self.clock())
        self.wakeup.set()
        return await self.status()

    async def trigger_plan_once(
        self, *, now: float | None = None, automatic: bool = False
    ) -> dict[str, Any]:
        await self.initialize()
        running = self._background.get("plan-work")
        if running and not running.done():
            return await asyncio.shield(running)
        if automatic and self.planner.next_plan_at > (self.clock() if now is None else now):
            return {"status": "scheduled", "next_plan_at": self.planner.next_plan_at}
        task = self._start_background(
            "plan-work", self.planner.plan_once, now=now, automatic=automatic
        )
        return await asyncio.shield(task)

    def _start_background(self, name, call, *args, **kwargs):
        if current := self._background.get(name):
            if not current.done():
                return current
        task = asyncio.create_task(call(*args, **kwargs), name=f"life-{name}")
        self._background[name] = task

        def finished(worker):
            if self._background.get(name) is worker:
                self._background.pop(name)
            if not worker.cancelled() and (error := worker.exception()) is not None:
                log.warning(
                    "event=life_background_failed work=%s type=%s", name, type(error).__name__
                )

        task.add_done_callback(finished)
        return task

    async def tick_gatekeeper_once(
        self, *, now: float | None = None, wait: bool = True
    ) -> dict[str, Any]:
        await self.initialize()
        ts = self.clock() if now is None else now
        await self.service.world_state.experience.advance(ts)
        if self.config.enabled:
            if self.store.runtime.is_resting(ts):
                await self.exit_active_session(ts, reason="sleeping")
            elif self.store.runtime.day_rest_end(ts):
                active_mc = self.service.world_state.current.current_module == "minecraft"
                exited = await self.exit_active_session(ts, reason="day_rest")
                if active_mc and exited:
                    await self.service.world_state.experience.release_mc_after_day_rest_exit(
                        ts, succeeded=True
                    )
            async with self._gate_lock:
                await self.schedule_due(ts)
        rules = self._start_background("rules", self.rules.catch_up, ts)
        if wait:
            await asyncio.shield(rules)
        return await self.gatekeeper.tick(now=ts, wait=wait)

    async def run(self) -> None:
        self._running = True
        self.gatekeeper.workers.stopping = False
        next_gate = 0.0
        try:
            while True:
                self.wakeup.clear()
                try:
                    if not self.initialized:
                        await self.initialize()
                    now = self.clock()
                    if self.config.enabled:
                        if now >= next_gate or self._immediate_gate:
                            self._immediate_gate = False
                            next_gate = now + 60
                            await self.tick_gatekeeper_once(now=now, wait=False)
                        if now >= self.planner.next_plan_at and "plan-work" not in self._background:
                            self._start_background(
                                "planner", self.trigger_plan_once, now=now, automatic=True
                            )
                    else:
                        self._start_background("rules", self.rules.catch_up, now)
                except Exception:
                    log.warning("event=life_engine_error")
                now = self.clock()
                delay = 60.0
                if self.config.enabled and next_gate:
                    delay = max(0.1, min(delay, next_gate - now))
                    if self.planner.next_plan_at > now:
                        delay = min(delay, self.planner.next_plan_at - now)
                try:
                    await asyncio.wait_for(self.wakeup.wait(), delay)
                except TimeoutError:
                    pass
        finally:
            self._running = False
            await self.close()

    async def close(self) -> None:
        tasks = list(self._background.values())
        for task in tasks:
            task.cancel()
        await self.gatekeeper.workers.close()
        await asyncio.gather(*tasks, return_exceptions=True)
