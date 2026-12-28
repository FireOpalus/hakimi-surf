"""Planning context collection, opportunity signature, and agenda summary mixin."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from .budget_policy import PROACTIVE_LANE, paid_lane_available
from .life_agenda import agenda_items
from .life_engine_config import (
    NEAR_HORIZON_SECONDS,
    LifeEngineConfig,
    _bounded_plan_argument,
    _facade_attr,
    _PlanPreflight,
    _PlanSnapshot,
    _zone,
)
from .modules.base import sanitize_sensor_text


def _agenda_prompt_rows(rows: list[dict]) -> list[dict]:
    remaining = [r for r in rows if r["status"] in ("pending", "executing")]
    history = [r for r in rows if r["status"] not in ("pending", "executing")]
    return history[-6:] + remaining[:16]


class _PlannerContextMixin:
    """Read-only context assembly, near-horizon tracking, and snapshot building for the planner."""

    async def _collect_owner_planning_context(self, ts: float) -> dict[str, Any]:
        hub = getattr(self.service, "memory_hub", None)
        if hub is None or not hasattr(hub, "recall_context"):
            return {}
        try:
            ctx = await hub.recall_context(None, "", mode="planner", now=ts)
            return dict(ctx) if isinstance(ctx, dict) else {}
        except Exception:
            return {}

    async def _recent_completed_intents(self, ts: float) -> list[dict[str, str]]:
        sanitize_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT COALESCE(NULLIF(action_name,''), action_type) AS action, "
                "updated_at, CASE WHEN origin='planner' AND target_scope='' AND "
                "json_extract(gate_condition_json,'$.private_note') IS NOT 0 "
                "THEN '{}' ELSE intent_note_json END AS intent_note_json, "
                "target_scope <> '' AS owner_directed "
                "FROM scheduled_intents "
                "WHERE status='done' AND updated_at>=? "
                "AND (target_scope='' OR target_scope LIKE 'owner:%' "
                "OR target_scope LIKE 'boundowner:%') "
                "ORDER BY updated_at DESC LIMIT 5",
                (ts - 86400.0,),
            )
        items: list[dict[str, str]] = []
        for row in rows:
            try:
                parsed = json.loads(row["intent_note_json"] or "{}")
            except ValueError:
                parsed = {}
            raw_note = parsed.get("note") if isinstance(parsed, dict) else parsed
            note_clean = sanitize_fn(str(raw_note or ""), self.s, max_tokens=36)
            items.append(
                {
                    "time": self._local(float(row["updated_at"])).strftime("%m-%d %H:%M"),
                    "action": str(row["action"] or ""),
                    "note": note_clean,
                    **({"visibility": "owner_private"} if row["owner_directed"] else {}),
                }
            )
        return items

    async def _merge_module_planning_contexts(
        self, active_modules: list[Any], cfg: LifeEngineConfig, ts: float
    ) -> tuple[dict[str, Any], dict[str, str]]:
        sanitize_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)
        planning_context: dict[str, Any] = {}
        module_fingerprints: dict[str, str] = {}
        ctx_chunks = (
            await asyncio.gather(
                *(module.planning_context(self.service, cfg, ts) for module in active_modules)
            )
            if active_modules
            else []
        )
        for module, ctx_chunk in zip(active_modules, ctx_chunks, strict=True):
            for k, v in ctx_chunk.items():
                if k == "available_groups" and isinstance(v, list):
                    existing = list(planning_context.get(k) or [])
                    for item in v:
                        if item not in existing:
                            existing.append(item)
                    planning_context[k] = existing[:32]
                elif k in {"owner_dm_available", "desktop_active_recently"} and isinstance(v, bool):
                    planning_context[k] = bool(planning_context.get(k, False)) or v
                else:
                    planning_context[k] = v
            fp = sanitize_fn(module.planning_fingerprint(), self.s, max_tokens=64)
            if fp:
                module_fingerprints[module.module_id] = fp
        return planning_context, module_fingerprints

    def _opportunity_signature(
        self,
        *,
        offered: set[str],
        day_rest_available: bool,
        known_modules: set[str],
        planning_context: dict[str, Any],
        budget: dict[str, Any],
        ledger_due_digest: str,
        module_fingerprints: dict[str, str],
        near_has_pending: bool,
    ) -> str:
        ws = self.service.world_state
        paid_lane_fn = _facade_attr("paid_lane_available", paid_lane_available)
        return self.store.vault.digest(
            "planner-opportunities",
            json.dumps(
                {
                    "actions": sorted(offered),
                    "day_rest_available": day_rest_available,
                    "modules": sorted(known_modules),
                    "audiences": planning_context.get("available_groups", []),
                    "owner_available": planning_context.get("owner_dm_available", False),
                    "focus_lock": ws.current.current_module if ws.proactive_suspended() else None,
                    "funded": paid_lane_fn(budget, PROACTIVE_LANE),
                    "ledger_due": ledger_due_digest,
                    "module_fp": module_fingerprints,
                    "near_horizon_has_pending": near_has_pending,
                },
                sort_keys=True,
            ),
        )

    async def _collect_planning_snapshot(
        self, ts: float, preflight: _PlanPreflight
    ) -> _PlanSnapshot:
        cfg = self.config
        ws = self.service.world_state
        current = ws.current
        events = await ws.unconsumed_events(limit=20)
        modules_reg = self.service.modules
        # Remember providers before their asynchronous reads. A plugin can disconnect
        # after supplying private context and disappear from the active registry.
        owner_only_modules = {
            module.module_id
            for module in modules_reg.active()
            if "owner_context_only" in getattr(module, "capabilities", ())
        }
        module_data = await modules_reg.context_data(limit=4, now=ts)
        sensors = await modules_reg.collect_sensor_summaries()
        active_modules = list(modules_reg.active())
        known_modules = {"idle", *(m.module_id for m in active_modules)}
        planning_context, module_fingerprints = await self._merge_module_planning_contexts(
            active_modules, cfg, ts
        )

        if self.ledger is not None:
            ledger_items, ledger_due_digest, next_ledger_due = await self.ledger.planner_state(ts)
        else:
            ledger_items, ledger_due_digest, next_ledger_due = ([], "", None)
        owner_ctx = await self._collect_owner_planning_context(ts)
        tainted_by_owner_memory = (
            bool(owner_ctx)
            or any(item.visibility == "owner_private" for item in ledger_items)
            or any(key in owner_only_modules for key in module_data.get("module_context", {}))
        )

        budget = await self.store.budget_status()
        active_session = self.engine.active_session_exit()
        can_release_mc = (
            active_session is not None
            and getattr(active_session[0], "module_id", active_session[0]) == "minecraft"
        )
        preferences = await ws.experience.preferences(ts, allow_release_mc=can_release_mc)
        preferences["day_rest_available"] = (
            preferences["day_rest_available"] and self.engine.day_rest_limit(ts) > ts
        )
        paid_lane_fn = _facade_attr("paid_lane_available", paid_lane_available)
        available_actions = [
            action
            for action in self.engine.catalog.view(cfg.action_modes, planner=True)
            if not action["budget_lane"] or paid_lane_fn(budget, action["budget_lane"])
        ]
        offered = {action["name"] for action in available_actions}
        agenda_day_iso = preflight.calendar.day.isoformat()
        agenda_items_fn = _facade_attr("agenda_items", agenda_items)
        async with self.store.lock:
            agenda_rows = await agenda_items_fn(self.store, agenda_day_iso)
        if any(r.get("owner_directed") for r in _agenda_prompt_rows(agenda_rows)):
            tainted_by_owner_memory = True
        near_horizon = await self._near_horizon_summary(preflight.calendar, ts, rows=agenda_rows)
        zone = _facade_attr("_zone", _zone)(self.s.bot_timezone)
        current_world_state: dict[str, Any] = {
            "current_module": current.current_module,
            "focus_level": current.focus_level,
            "mood": current.mood,
            **preferences,
            "energy": current.energy,
            "boredom": current.boredom,
        }
        if active_session is not None:
            current_world_state["active_session_exit_action"] = active_session[1].name
        elif (
            not preflight.checkpoint
            and not near_horizon["has_pending"]
            and not events
            and not ledger_items
            and not ledger_due_digest
            and next_ledger_due is None
            and not any(
                r["status"] in {"pending", "executing"} and r["expire_at"] > ts for r in agenda_rows
            )
        ):
            dreams = getattr(self.service, "dreams", None)
            if dreams is not None and (hint := await dreams.inspiration(ts)):
                current_world_state["dream_hint"] = hint
        public_events = [ev for ev in events if not ev.payload.get("private_first")]
        handled_event_ids: set[str] = set()
        if public_events:
            ev_ids = [ev.id for ev in public_events]
            placeholders = ",".join("?" for _ in ev_ids)
            async with self.store.lock:
                tbls = {
                    str(r[0])
                    for r in await self.store.all(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name IN ('world_news','scheduled_intents','pending_shares')"
                    )
                }
                if "world_news" in tbls:
                    for r in await self.store.all(
                        f"SELECT event_id FROM world_news WHERE audience='' "
                        f"AND shared_at IS NOT NULL AND event_id IN ({placeholders})",
                        tuple(ev_ids),
                    ):
                        handled_event_ids.add(str(r[0]))
                if "scheduled_intents" in tbls:
                    for r in await self.store.all(
                        f"SELECT source_event_id FROM scheduled_intents "
                        f"WHERE source_event_id IN ({placeholders}) "
                        f"AND (action_name='social.speak' OR action_name LIKE '%.speak') "
                        f"AND (status IN ('done','uncertain') "
                        f"OR (status IN ('pending','executing') AND expire_at>?))",
                        (*ev_ids, ts),
                    ):
                        handled_event_ids.add(str(r[0]))
                if "pending_shares" in tbls:
                    for r in await self.store.all(
                        f"SELECT source_event_id FROM pending_shares "
                        f"WHERE source_event_id IN ({placeholders}) "
                        f"AND (status='delivered' OR (status='pending' AND expires_at>?))",
                        (*ev_ids, ts),
                    ):
                        handled_event_ids.add(str(r[0]))
        planner_payload: dict[str, Any] = {
            "local_time": preflight.local_dt.strftime("%Y-%m-%d %H:%M"),
            "weekday": ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[
                preflight.local_dt.weekday()
            ],
            "module_sensors": sensors,
            "unconsumed_events": [
                {
                    "id": ev.id,
                    "source_module": ev.source_module,
                    "event_type": ev.event_type,
                    "importance": ev.importance,
                    "payload": ev.payload,
                    **({"share_already_handled": True} if ev.id in handled_event_ids else {}),
                }
                for ev in public_events
            ],
            **module_data,
            "available_actions": available_actions,
            **planning_context,
            "current_world_state": current_world_state,
            "available_modules": sorted(known_modules),
        }
        if ledger_items:
            planner_payload["pending_ledger_events"] = [
                item.to_planner_dict(ts, zone) for item in ledger_items
            ]
        if owner_ctx:
            planner_payload["owner_recent_context"] = owner_ctx
        if preflight.morning:
            recent_done = await self._recent_completed_intents(ts)
            if recent_done:
                planner_payload["recent_completed_intents"] = recent_done
                if any(item.get("visibility") == "owner_private" for item in recent_done):
                    tainted_by_owner_memory = True

        if tainted_by_owner_memory and not preflight.checkpoint:
            # A module with no chat target can still post a public event or submit
            # a search. Don't invite text that cannot safely be sent to it.
            safe_actions = []
            for action in available_actions:
                if action["audience"] == "internal":
                    fields = {
                        k: v for k, v in action["arguments"].items() if _bounded_plan_argument(v)
                    }
                    if not fields.keys() >= set(action["required"]):
                        continue
                    action = {**action, "arguments": fields}
                safe_actions.append(action)
            planner_payload["available_actions"] = safe_actions
            offered = {action["name"] for action in safe_actions}

        signature = self._opportunity_signature(
            offered=offered,
            day_rest_available=preferences["day_rest_available"],
            known_modules=known_modules,
            planning_context=planning_context,
            budget=budget,
            ledger_due_digest=ledger_due_digest,
            module_fingerprints=module_fingerprints,
            near_has_pending=near_horizon["has_pending"],
        )
        return _PlanSnapshot(
            day=preflight.day,
            local_dt=preflight.local_dt,
            zone=zone,
            calendar=preflight.calendar,
            agenda_day_iso=agenda_day_iso,
            agenda_rows=agenda_rows,
            near_horizon=near_horizon,
            events=events,
            known_modules=known_modules,
            planning_context=planning_context,
            module_fingerprints=module_fingerprints,
            ledger_due_digest=ledger_due_digest,
            next_ledger_due=next_ledger_due,
            tainted_by_owner_memory=tainted_by_owner_memory,
            budget=budget,
            preferences=preferences,
            offered=offered,
            active_session=active_session,
            planner_payload=planner_payload,
            signature=signature,
        )

    async def _near_horizon_summary(
        self, calendar, now: float, *, rows: list[dict] | None = None
    ) -> dict[str, Any]:
        horizon_end = now + _facade_attr("NEAR_HORIZON_SECONDS", NEAR_HORIZON_SECONDS)
        if rows is None:
            agenda_items_fn = _facade_attr("agenda_items", agenda_items)
            async with self.store.lock:
                rows = await agenda_items_fn(self.store, calendar.day.isoformat())
        pending_count = sum(
            1
            for r in rows
            if r["status"] in ("pending", "executing")
            and r["expire_at"] > now
            and r["execute_after"] <= horizon_end
        )
        awake_sec = sum(
            max(0.0, min(b, horizon_end) - max(a, now))
            for a, b in calendar.windows
            if b > now and a < horizon_end
        )
        return {
            "window_hours": 3,
            "window_end": self._local(horizon_end).strftime("%H:%M"),
            "pending_count": pending_count,
            "has_pending": pending_count > 0,
            "awake_minutes_left": round(awake_sec / 60),
        }

    async def agenda_context(
        self,
        calendar,
        now,
        morning,
        *,
        near_horizon: dict[str, Any] | None = None,
        rows: list[dict] | None = None,
    ):
        if rows is None:
            agenda_items_fn = _facade_attr("agenda_items", agenda_items)
            async with self.store.lock:
                rows = await agenda_items_fn(self.store, calendar.day.isoformat())
        reserved = []
        for module in self.service.modules.active():
            for slot in self.service.modules.schedules_for(module):
                at = await self.engine.next_slot_at(module, slot, now)
                if at is not None and self._local(at).date() == calendar.day:
                    reserved.append(
                        {"action": slot.name, "time": self._local(at).strftime("%H:%M")}
                    )
        return {
            "planning_mode": "morning" if morning else "revision",
            "outbound_quiet_hours": self.config.quiet_hours,
            "activity_windows": [
                [
                    self._local(a).strftime("%H:%M"),
                    self._local(b).strftime("%H:%M")
                    if self._local(b).date() == calendar.day
                    else "24:00",
                ]
                for a, b in calendar.windows
                if b > now
            ],
            "near_horizon": (
                near_horizon
                if near_horizon is not None
                else await self._near_horizon_summary(calendar, now, rows=rows)
            ),
            "today_agenda": [
                {
                    "id": r["id"],
                    "action": r["action_name"],
                    "time": self._local(r["execute_after"]).strftime("%H:%M"),
                    "status": r["status"],
                    "note": r["note"],
                }
                for r in _agenda_prompt_rows(rows)
            ],
            "reserved_activities": reserved,
        }
