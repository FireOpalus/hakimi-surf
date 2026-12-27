"""Phase 1B mixin: initial turn input loading, gatekeeper screening, and post-gate session."""

from __future__ import annotations

import asyncio
import dataclasses
import re
import time
import uuid
from typing import Any

from .bot_server import is_persona_owner
from .gateway import redact_excerpt
from .link_preview import sanitize_previews_for_prompt
from .security import Rejected, authorize, owner
from .service_turn_types import TurnContext, _resolve_facade


class _ServiceTurnScreenMixin:
    """Initial turn input/payload build, gatekeeper screening, resonance, and post-gate session."""

    async def _load_initial_turn_input(self, ctx: TurnContext) -> dict[str, Any] | None:
        if not ctx.message.context_expanded and not ctx.affection_prob_skip:
            ctx.message = await self.expand_forwards(ctx.message)
        message = ctx.message
        members = ctx.members
        if ctx.img_limit > 0 and not ctx.affection_prob_skip:
            images, image_sources = await self.message_images(
                message, members or [message], [], limit=ctx.img_limit
            )
            if ctx.aff_active and ctx.caps.low_res_images_only and images:
                images = [dataclasses.replace(i, resolution="low") for i in images]
            ctx.images, ctx.image_sources = images, image_sources
        if not ctx.affection_prob_skip:
            ctx.audios, ctx.audio_sources, ctx.audio_durations = await self.message_audios(
                message, members or [message], []
            )
        # Open exactly one physical database; never search other conversations.
        session = await self.sessions.snapshot(message)
        history = session["recent_messages"]
        ctx.session = session
        ctx.history = history
        ctx.job["_reply_sources"] = {"history": [m["seq"] for m in history if "seq" in m]}
        redact_fn = _resolve_facade("redact_excerpt", redact_excerpt)
        if message.kind == "private" and session.get("enabled") and history:
            ctx.frozen_relevance = [
                redact_fn(
                    f"{item.get('role', 'user')}: {item.get('text', '')}",
                    self.s,
                    limit=240,
                )
                for item in history[-16:]
                if isinstance(item, dict) and str(item.get("text", "")).strip()
            ]
        else:
            ctx.frozen_relevance = []
        previews: list[Any] = []
        for m in members:
            task = self.enrichments.pop(self.store.event_key(m), None)
            if not task:
                continue
            if ctx.affection_prob_skip:
                cancel = getattr(task, "cancel", None)
                if callable(cancel):
                    cancel()
                continue
            previews.extend(await task)
        ctx.previews = previews
        ctx.payload = self._build_initial_turn_payload(ctx)
        current = {
            key: ctx.payload[key]
            for key in ("current_message", "current_sender", "surface", "directly_addressed")
        }
        prompt_previews = sanitize_previews_for_prompt(previews, limit=2)
        if prompt_previews:
            current["web_preview_untrusted"] = prompt_previews
        authorize_fn = _resolve_facade("authorize", authorize)
        if not authorize_fn(message, self.s) or self.store.runtime.is_resting_for(message):
            return None
        return current

    def _build_initial_turn_payload(self, ctx: TurnContext) -> dict[str, Any]:
        message = ctx.message
        members = ctx.members
        session = ctx.session
        payload: dict[str, Any] = {
            "current_message": message.text,
            "current_batch_items": [
                {
                    "event_id": m.event_id,
                    "sender_id": m.user_id,
                    "sender_nickname": m.sender_nickname or "群友",
                    "text": message.text if len(members) == 1 else m.text,
                }
                for m in members
            ],
            "current_sender": (
                {
                    "nickname": message.sender_nickname or "群友",
                    "qq": message.user_id,
                }
                if message.platform in {"onebot", "qq"}
                else {
                    "nickname": message.sender_nickname or "群友",
                    "platform": message.platform,
                    "user_id": message.user_id,
                }
            ),
            "surface": message.kind,
            "directly_addressed": message.addressed,
            "recent_messages": ctx.history,
            "rolling_summary": session["rolling_summary"],
            "session_epoch": session["epoch"],
            "session_enabled": session.get("enabled", False),
            "interaction_chains": session.get("interaction_chains", {}),
            "allowed_reply_ids": [
                m.event_id
                for m in members
                if re.fullmatch(r"-?[0-9]{1,30}", m.event_id)
                and (not self.bot_guard.known_bot(m) or self.bot_guard.is_owner_invited(m))
            ],
            "history_revision": session.get("history_revision", 0),
            "context_status": [
                {"event_id": m.event_id, "states": m.context_status}
                for m in members or [message]
                if m.context_status
            ],
        }
        prompt_previews = sanitize_previews_for_prompt(ctx.previews, limit=2)
        if prompt_previews:
            payload["web_preview_untrusted"] = prompt_previews
        if ctx.image_sources:
            payload["image_sources"] = ctx.image_sources
        if ctx.audio_sources:
            payload["audio_sources"] = ctx.audio_sources
        return payload

    async def _screen_and_admit_history(self, ctx: TurnContext, current: dict[str, Any]) -> bool:
        message = ctx.message
        if message.kind == "group":
            # A recall can arrive while link previews are still in flight.
            ctx.frozen_relevance = await self.store.runtime.filters.group_context(message, limit=24)
        ctx.audit_id = uuid.uuid4().hex
        ctx.job["_audit_id"] = ctx.audit_id
        try:
            ctx.module_queries = self.life_engine.query_options(message=message)
            ctx.intent = await self.ai.screen(
                current,
                ctx.job["subject"],
                purpose="message",
                group=message.kind == "group",
                message=message,
                search_request=ctx.search_request,
                before_call=ctx.guard,
                audit_id=ctx.audit_id,
                audit_job_id=ctx.job["id"],
                **({"module_queries": ctx.module_queries} if ctx.module_queries else {}),
                **({"relevance_context": ctx.frozen_relevance} if ctx.frozen_relevance else {}),
                **({"images": [i.gate() for i in ctx.images]} if ctx.images else {}),
                **({"audios": [a.gate() for a in ctx.audios]} if ctx.audios else {}),
            )
        except Rejected as exc:
            if (
                len(ctx.members) == 1
                and not ctx.previews
                and str(exc) in {"prompt_injection", "content_blocked"}
            ):
                await self.moderation.record_strike(
                    message, str(exc), nickname=message.sender_nickname
                )
                if ctx.aff_active:
                    update = await ctx.aff.record_violation(message, str(exc))
                    if update.blacklisted_now:
                        await self._enqueue_affection_farewell(
                            ctx.job,
                            message,
                            ctx.members,
                            ctx.session,
                            ctx.watermark,
                            ctx.audit_id,
                            update,
                        )
                        await self._alert_affection_blacklisted(message, update)
            raise
        if not _resolve_facade("authorize", authorize)(message, self.s):
            await self.store.runtime.filters.update_audit(ctx.audit_id, "cancelled", "unauthorized")
            return False
        ctx.sandbox = getattr(ctx.intent, "sandbox_mode", False)
        is_owner_fn = _resolve_facade("is_persona_owner", is_persona_owner)
        if not ctx.sandbox and is_owner_fn(message, self.s) and hasattr(self, "world_state"):
            await self.world_state.experience.touch_owner(self.world_state.clock())
        await self._check_inbound_resonance_engagement(ctx)
        if self.diary and not ctx.sandbox:
            await self.diary.group(ctx.job["id"], message, members=ctx.members)
        if not ctx.sandbox:
            if not await self.sessions.admit_history(
                message,
                ctx.members,
                expected_epoch=ctx.session["epoch"],
                **({"audio_durations": ctx.audio_durations} if ctx.audio_durations else {}),
            ):
                await self.store.runtime.filters.update_audit(
                    ctx.audit_id, "cancelled", "epoch_changed"
                )
                return False
            self.compressor.schedule(message)
        if ctx.intent == "ignore":
            if not ctx.affection_prob_skip:
                await self._maybe_enqueue_lurk_emoji(ctx)
            return False
        if ctx.affection_prob_skip:
            self.counters["affection_prob_ignored"] += 1
            await self.store.runtime.filters.update_audit(
                ctx.audit_id, "no_reply", "affection_prob_ignored"
            )
            return False
        await self._prepare_post_gate_session(ctx)
        return True

    async def _check_inbound_resonance_engagement(self, ctx: TurnContext) -> None:
        resonance = getattr(self, "share_resonance", None)
        if (
            ctx.sandbox
            or resonance is None
            or not getattr(resonance, "ready", False)
            or self.bot_guard.known_bot(ctx.message)
        ):
            return
        res_scope = self._resonance_scope_for_message(ctx.message)
        if not res_scope:
            return
        try:
            time_mod = _resolve_facade("time", time)
            engage_now = (
                self.world_state.clock() if hasattr(self, "world_state") else time_mod.time()
            )
            await resonance.check_inbound_engagement(res_scope, now=engage_now)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.record("share_resonance_engage_error", emit_audit=False)

    async def _prepare_post_gate_session(self, ctx: TurnContext) -> None:
        message = ctx.message
        if not ctx.sandbox:
            fresh = await self.sessions.snapshot(message)
            current_events = {m.event_id for m in ctx.members}
            ctx.history = [
                item
                for item in fresh["recent_messages"]
                if item.get("event_id") not in current_events
            ]
            ctx.payload.update(
                recent_messages=ctx.history,
                rolling_summary=fresh["rolling_summary"],
                history_revision=fresh.get("history_revision", 0),
                session_enabled=fresh.get("enabled", False),
                interaction_chains=fresh.get("interaction_chains", {}),
            )
        else:
            ctx.history = []
            ctx.payload.update(
                recent_messages=[],
                rolling_summary="",
                session_enabled=False,
                interaction_chains={},
            )
            ctx.payload.pop("owner_notebook_snapshot", None)
            ctx.payload.pop("owner_core_memory", None)
            ctx.payload.pop("owner_recalled_memories", None)
            ctx.payload.pop("近期群聊巡逻记忆（只读背景）", None)
        ctx.job["_reply_sources"] = {"history": [m["seq"] for m in ctx.history if "seq" in m]}
        # Ambient group traffic only becomes a conversation once the gate opts in.
        if not ctx.direct_chat:
            await ctx.turn.enter_async_context(self.world_state.experience.chatting())
        invited_bots: set[str] = set()
        owner_fn = _resolve_facade("owner", owner)
        if not ctx.sandbox and len(ctx.members) == 1 and owner_fn(message, self.s):
            invited_bots = await self.bot_guard.invite(message)
        if self.bot_guard.known_bot(message) and await self.bot_guard.allowed_reply_target(
            message, message.user_id
        ):
            invited_bots.add(message.user_id)
        ctx.invited_bots = invited_bots
