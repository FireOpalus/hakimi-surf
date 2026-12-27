"""Action resolution, read-only queries, resonance enqueueing, shadow checks, and evidence."""

from __future__ import annotations

import json
import uuid
from typing import Any

from .life_engine_config import _facade_attr, _has_free_text_arguments
from .modules.actions import ActionCall, Outcome, reject_reason
from .modules.base import sanitize_sensor_text
from .social import bound_owner, resolve_owner_scope
from .world_state import (
    IntentTicketCreate,
    PrivateEventScope,
    _sanitize_payload,
    private_event_for_owner,
)


class _LifeEngineActionsMixin:
    """Action catalog dispatch, scope verification, resonance enqueueing, and event evidence."""

    def options_for(self, spec, cfg):
        module = self.service.modules.get(self.catalog.owners[spec.name])
        return module.scheduling(cfg)

    def query_options(self, *, message=None) -> dict[str, str]:
        """Trusted, read-only capabilities available to this turn's router."""
        return {
            spec.name: spec.description
            for spec in self.catalog.actions.values()
            if "query" in spec.origins and not self._query_issue(spec, message)
        }

    def _query_issue(self, spec, message=None) -> str | None:
        if self.config.action_modes.get(spec.name) == "off":
            return "action_disabled"
        module_id = self.catalog.owners[spec.name]
        module = self.service.modules.get(module_id)
        if "owner_context_only" in getattr(module, "capabilities", ()) and (
            message is None or message.kind != "private" or not bound_owner(message, self.s)
        ):
            return "owner_context_only"
        return self.catalog.inactive_reason(module_id) or spec.unavailable()

    async def query(self, name: str, *, message=None) -> Outcome:
        """Serve an immediate read for chat, an installed module or the admin console."""
        spec = self.catalog.get(name)
        if not spec or "query" not in spec.origins:
            return Outcome("gated_skip", "unknown_query")
        if reason := self._query_issue(spec, message):
            return Outcome("gated_skip", reason)
        call = ActionCall(
            {"origin": "query", "action_name": name},
            spec.arguments(),
            self.clock(),
            still_allowed=lambda: not self._query_issue(spec, message),
        )
        result = await spec.run(call)
        if reason := self._query_issue(spec, message):
            return Outcome("gated_skip", reason)
        return result

    def resolve(self, ticket: dict, *, admin: bool = False):
        origin = ticket.get("origin")
        if (origin == "admin") != admin:
            raise ValueError("action_origin_forbidden")
        is_resonance = origin == "resonance"
        catalog_ticket = {**ticket, "origin": "rule"} if is_resonance else ticket
        spec = self.catalog.resolve(catalog_ticket)
        source = self.service.modules.get(ticket.get("source_module", ""))
        if source and source.inactive_reason:
            raise ValueError(source.inactive_reason)
        mode = self.config.action_modes.get(spec.name, "active")
        if mode == "off":
            raise ValueError("action_disabled")
        if mode in {"legacy", "shadow"}:
            spec = self.catalog.resolve(catalog_ticket, compatibility=True)
        recipient = ticket.get("target_scope", "")
        selected = getattr(self.service, "proactive", None)
        verified_owner = False
        if recipient.startswith(("owner:", "boundowner:")):
            resolve_owner_fn = _facade_attr("resolve_owner_scope", resolve_owner_scope)
            matched = resolve_owner_fn(recipient, self.s)
            if matched is None:
                raise ValueError("unauthorized_scope")
            verified_owner = True
            plat, _ = matched
            owner_mod = self.catalog.owners.get(spec.name)
            mod_obj = self.service.modules.get(owner_mod) if owner_mod else None
            chat_plats = getattr(mod_obj, "chat_platforms", ()) if mod_obj is not None else ()
            if spec.social and chat_plats and plat not in chat_plats:
                raise ValueError("unauthorized_scope")
            if spec.owner_only and selected is not None and spec.name == selected.action_name:
                if recipient != selected.target_scope or not selected.configured:
                    raise ValueError("unauthorized_scope")
        elif spec.owner_only:
            raise ValueError("unauthorized_scope")
        if is_resonance:
            if not spec.social:
                raise ValueError("action_origin_forbidden")
            if not verified_owner:
                gate_cond = ticket.get("gate_condition")
                if not (
                    isinstance(gate_cond, dict) and gate_cond.get("untainted_public_share") is True
                ):
                    raise ValueError("action_origin_forbidden")
        if spec.social:
            scope = ticket["target_scope"]
            if self.service.modules.normalize_recipient(scope) != scope:
                raise ValueError("unauthorized_scope")
            if not self.service.modules.permits_recipient(scope, self.config):
                raise ValueError("action_disabled")
        args = spec.arguments.model_validate(ticket.get("arguments", {}))
        if (
            origin == "planner"
            and not verified_owner
            and "gate_condition" in ticket
            and ticket["gate_condition"].get("private_note") is not False
            and _has_free_text_arguments(args)
        ):
            # Old pending plans predate the validation at plan creation. Reject the
            # operation as a whole instead of executing it with a different goal.
            raise ValueError("invalid_action_arguments")
        return spec, args

    async def enqueue_resonance_intent(
        self,
        *,
        action_name: str,
        target_module: str,
        target_scope: str,
        action_type: str,
        execute_after: float,
        expire_at: float,
        intent_note: str | dict[str, Any],
        gate_condition: dict[str, Any],
        dedupe_key: str,
        mood: str = "",
        source_module: str = "",
        source_event_id: str = "",
        arguments: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> str:
        """Enqueue a verified untainted resonance social ticket (bypasses Planner taint wall)."""
        if not self.config.enabled or not self.config.resonance_enabled:
            raise ValueError("action_disabled")
        ts = self.clock() if now is None else float(now)
        # Validate fields strictly through IntentTicketCreate (anti-prewritten-speech & bounds).
        validated = IntentTicketCreate(
            action_name=action_name,
            target_module=target_module,
            target_scope=target_scope,
            action_type=action_type,
            arguments=arguments or {},
            origin="rule",
            source_module=source_module,
            source_event_id=source_event_id,
            dedupe_key=dedupe_key,
            execute_after=execute_after,
            expire_at=expire_at,
            mood=mood,
            gate_condition=gate_condition,
            intent_note=intent_note,
        )
        # Enforce resonance origin rules (social-only; groups require untainted_public_share=True).
        resonance_ticket = {**validated.model_dump(), "origin": "resonance"}
        self.resolve(resonance_ticket)

        sanitize_payload_fn = _facade_attr("_sanitize_payload", _sanitize_payload)
        sanitize_sensor_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)
        async with self.store.transaction():
            if validated.dedupe_key:
                existing = await self.store.one(
                    "SELECT id FROM scheduled_intents WHERE dedupe_key=?",
                    (validated.dedupe_key,),
                )
                if existing:
                    return str(existing[0])
            intent_id = uuid.uuid4().hex
            gate_json = json.dumps(
                sanitize_payload_fn(validated.gate_condition, self.s),
                ensure_ascii=False,
            )
            if isinstance(validated.intent_note, dict):
                note_obj: dict[str, Any] = sanitize_payload_fn(validated.intent_note, self.s)
            elif validated.intent_note:
                note_obj = {"note": sanitize_sensor_fn(validated.intent_note, self.s)}
            else:
                note_obj = {}
            note_json = json.dumps(note_obj, ensure_ascii=False)
            args_json = json.dumps(
                sanitize_payload_fn(validated.arguments, self.s), ensure_ascii=False
            )
            await self.store.db.execute(
                "INSERT INTO scheduled_intents(id,created_at,execute_after,expire_at,target_module,"
                "target_scope,action_type,mood,gate_condition_json,intent_note_json,updated_at,"
                "action_name,arguments_json,origin,source_module,source_event_id,dedupe_key)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    intent_id,
                    ts,
                    validated.execute_after,
                    validated.expire_at,
                    validated.target_module,
                    validated.target_scope,
                    validated.action_type,
                    validated.mood,
                    gate_json,
                    note_json,
                    ts,
                    validated.action_name,
                    args_json,
                    "resonance",
                    validated.source_module,
                    validated.source_event_id,
                    validated.dedupe_key,
                ),
            )
        self._immediate_gate = True
        self.wakeup.set()
        return intent_id

    async def compare_shadow(self, ticket: dict):
        raw_name = ticket.get("action_name") or self.catalog.old_name(ticket)
        name = self.catalog.canonical_name(raw_name) or raw_name
        if self.config.action_modes.get(name) != "shadow":
            return
        catalog_ticket = (
            {**ticket, "origin": "rule"} if ticket.get("origin") == "resonance" else ticket
        )
        results = []
        for compat in (True, False):
            try:
                spec = self.catalog.resolve(catalog_ticket, compatibility=compat)
                spec.arguments.model_validate(ticket.get("arguments", {}))
                results.append(spec.name)
            except ValueError as exc:
                results.append(reject_reason(exc))
        async with self.store.transaction():
            await self.store.db.execute(
                "UPDATE scheduled_intents SET shadow_result=? WHERE id=? AND status='pending'",
                (" → ".join(results), ticket["id"]),
            )

    async def evidence(self, ticket: dict) -> dict:
        # A planner cannot supply a reference; pre-migration rows used a local gate_condition.
        if ticket["origin"] == "legacy":
            reference = (ticket.get("gate_condition") or {}).get("milestone_event_id")
            if not reference:
                return {}
            # Old internal build plans referenced the video event by ID; social evidence
            # must match its claimed source before it can cross a focus lock.
            async with self.store.lock:
                row = await self.store.one(
                    "SELECT * FROM global_events WHERE id=? AND (?='' OR source_module=?)",
                    (reference, ticket["target_scope"], ticket["target_module"]),
                )
        elif ticket["origin"] == "rule" and ticket["source_event_id"]:
            async with self.store.lock:
                row = await self.store.one(
                    "SELECT e.* FROM global_events e JOIN life_rule_receipts r ON r.event_id=e.id "
                    "WHERE r.intent_id=? AND e.id=? AND e.source_module=?",
                    (ticket["id"], ticket["source_event_id"], ticket["source_module"]),
                )
        else:
            return {}
        if not row:
            return {}
        payload = self.service.world_state.public_event_from_row(row).payload
        owner_check = _facade_attr("private_event_for_owner", private_event_for_owner)
        if payload.get("private_first") and not owner_check(
            payload, ticket["target_scope"], self.s
        ):
            raise PrivateEventScope("private_event_scope")
        return {
            "source_module": row["source_module"],
            "event_type": row["event_type"],
            "payload": {k: v for k, v in payload.items() if k != "audience"},
        }
