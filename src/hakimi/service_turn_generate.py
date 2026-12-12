"""Phase 4C mixin: chat route resolution, generation, action parsing, and rewrite loop."""

from __future__ import annotations

from typing import Any

from .bot_server import is_persona_owner
from .generation_policy import Scenario
from .mentions import parse_reply
from .outbound_actions import parse_actions
from .outgoing import (
    platform_supports_quick_ack,
    platform_supports_typing,
    send_platform_typing,
)
from .routing import RouteDecision
from .security import Rejected
from .service_turn_types import (
    TurnContext,
    _actions_have_deliverable_content,
    _extract_raw_lookup_request,
    _resolve_facade,
    _TurnGenerationOutcome,
)
from .web_search import sanitize_model_search_query


class _ServiceTurnGenerateMixin:
    """Phase 4 entrypoint, chat routing, generation, action parsing, and lookup rewrite loop."""

    async def _phase_generate_turn(self, ctx: TurnContext) -> _TurnGenerationOutcome:
        bvid = await self._resolve_turn_bvid(ctx)
        if bvid:
            result = await self._run_bili_video_turn(ctx, bvid)
            return _TurnGenerationOutcome(result=result)
        return await self._run_chat_generation(ctx)

    def _clamp_tier_for_affection(self, ctx: TurnContext, tier: int) -> int:
        if ctx.aff_active:
            tier = min(tier, ctx.caps.max_tier)
            if not ctx.caps.allow_carbon and tier >= 4:
                tier = 3
        return tier

    async def _resolve_chat_route(self, ctx: TurnContext) -> tuple[Any, int]:
        message = ctx.message
        self.store.groups.phase(message, "generating")
        chat_route = ctx.intent
        tier = getattr(ctx.intent, "tier", 2)
        if (
            ctx.payload.get("web_search_findings")
            or ctx.payload.get("url_context_findings")
            or ctx.file_attachments
            or ctx.late_images
            or (ctx.doodle_requested and ctx.allow_doodle)
            or any(i.resolution == "high" for i in ctx.images)
        ) and tier < 2:
            tier = 2
        tier = self._clamp_tier_for_affection(ctx, tier)
        if isinstance(ctx.intent, RouteDecision) and tier != getattr(ctx.intent, "tier", 2):
            chat_route = RouteDecision(
                str(ctx.intent),
                tier=tier,
                sandbox_mode=ctx.intent.sandbox_mode,
                need_memory_recall=ctx.intent.need_memory_recall,
                need_external_lookup=ctx.intent.need_external_lookup,
                module_query=ctx.intent.module_query,
                reply_score=getattr(ctx.intent, "reply_score", None),
                reply_threshold=getattr(ctx.intent, "reply_threshold", None),
            )
        quick_ack_fn = _resolve_facade("platform_supports_quick_ack", platform_supports_quick_ack)
        if tier >= 3 and not ctx.sandbox and quick_ack_fn(self, message):
            self.background(self.quick_ack(ctx.job, message, ctx.guard))
        if not ctx.sandbox and _resolve_facade(
            "platform_supports_typing", platform_supports_typing
        )(self, message):
            await _resolve_facade("send_platform_typing", send_platform_typing)(self, message)
        return chat_route, tier

    async def _generate_chat_once(
        self,
        ctx: TurnContext,
        active_route: Any,
        *,
        scenario: Scenario,
        batch: Any,
    ) -> str:
        ctx.gen_trace.clear()
        try:
            return await self.ai.generate(
                ctx.payload,
                ctx.job["subject"],
                scenario=scenario,
                deep=ctx.deep,
                route=active_route,
                message=ctx.message,
                before_call=ctx.guard,
                cancel_event=batch.cancel if batch else None,
                generation_trace=ctx.gen_trace,
                **({"images": ctx.images} if ctx.images else {}),
                **({"audios": ctx.audios} if ctx.audios else {}),
            )
        except BaseException:
            if ctx.gen_trace.get("chain_invalidate"):
                await self.sessions.invalidate_chains(ctx.message)
            raise
        finally:
            if ctx.gen_trace.get("thinking_level") or ctx.gen_trace.get("provider_diagnostics"):
                await self.store.runtime.filters.record_generation(
                    ctx.audit_id,
                    thinking_level=ctx.gen_trace.get("thinking_level"),
                    model_lane=ctx.gen_trace.get("model_lane"),
                    provider_incident=ctx.gen_trace.get("provider_incident"),
                    diagnostics=ctx.gen_trace.get("provider_diagnostics"),
                )

    def _parse_chat_actions(
        self,
        ctx: TurnContext,
        raw_output: str,
        *,
        tier: int,
        allow_search_req: bool,
        allow_bili_watch_only: bool = False,
    ) -> tuple[Any, str | None]:
        message = ctx.message
        allowed_poke = (
            set()
            if ctx.sandbox
            else set(ctx.allowed_at)
            if message.kind == "group"
            else {message.user_id}
        )
        allowed_aff_targets = {
            m.user_id for m in (ctx.members or [message]) if not self.bot_guard.known_bot(m)
        }
        allow_owner_actions = not ctx.sandbox and ctx.verified_owner_turn
        allowed_owner_action_names = (
            {a["action_name"] for a in ctx.owner_chat_actions} if allow_owner_actions else ()
        )
        registry = getattr(self, "modules", None)
        allow_longnick = (
            not ctx.sandbox
            and ctx.verified_owner_turn
            and registry is not None
            and hasattr(registry, "supports_presence_for")
            and registry.supports_presence_for(message.platform)
        )
        allow_web_search = allow_search_req and ctx.web_search_model_available
        allow_bili_lookup = (
            ctx.bili_watch_available
            if allow_bili_watch_only
            else (allow_search_req and ctx.bili_lookup_available)
        )
        allow_bili_owner_browse = (
            False if allow_bili_watch_only else (allow_search_req and ctx.bili_lookup_owner_browse)
        )
        allow_bili_watch = (
            ctx.bili_watch_available
            if allow_bili_watch_only
            else (allow_search_req and ctx.bili_watch_available)
        )
        parse_actions_fn = _resolve_facade("parse_actions", parse_actions)
        actions, folded = parse_actions_fn(
            raw_output,
            public=ctx.public,
            allowed_at=ctx.allowed_at,
            allowed_reply=ctx.allowed_reply,
            labels=self.memes.labels,
            settings=self.s,
            tier=tier,
            allowed_poke=allowed_poke,
            allow_longnick=allow_longnick,
            allow_sticker=(not ctx.aff_active or ctx.caps.allow_sticker),
            allow_emoji_like=(not ctx.aff_active or ctx.caps.allow_emoji_like),
            allow_poke_action=(
                (not ctx.aff_active or (ctx.caps.allow_poke and ctx.caps.allow_poke_inbound))
                and not (
                    ctx.silent_poke_only_turn
                    and any(int(n.get("delta", 0)) < 0 for n in ctx.silent_poke_notices.values())
                )
            ),
            allowed_affection_targets=allowed_aff_targets,
            allow_owner_chat_actions=allow_owner_actions,
            allowed_owner_chat_actions=allowed_owner_action_names,
            allow_voice=ctx.allow_voice,
            allow_sing_song=ctx.allow_sing_song,
            song_titles=self.songs.titles,
            allow_audio_gist=ctx.audio_turn,
            allow_web_search=allow_web_search,
            allow_bili_lookup=allow_bili_lookup,
            allow_bili_owner_browse=allow_bili_owner_browse,
            allow_bili_watch=allow_bili_watch,
            allow_doodle=ctx.allow_doodle,
        )
        if (
            allow_bili_watch_only
            and actions.bili_lookup is not None
            and actions.bili_lookup.mode != "watch_video"
        ):
            actions.bili_lookup = None
        return actions, folded

    def _bump_chat_route_tier(
        self, ctx: TurnContext, chat_route: Any, tier: int
    ) -> tuple[Any, int]:
        if tier >= 2:
            return chat_route, tier
        tier = self._clamp_tier_for_affection(ctx, 2)
        if isinstance(chat_route, RouteDecision):
            chat_route = RouteDecision(
                str(chat_route),
                tier=tier,
                sandbox_mode=chat_route.sandbox_mode,
                need_memory_recall=chat_route.need_memory_recall,
                need_external_lookup=True,
                module_query=chat_route.module_query,
                reply_score=getattr(chat_route, "reply_score", None),
                reply_threshold=getattr(chat_route, "reply_threshold", None),
            )
        return chat_route, tier

    async def _maybe_rewrite_with_model_search(
        self,
        ctx: TurnContext,
        generated: str,
        *,
        chat_route: Any,
        tier: int,
        scenario: Scenario,
        batch: Any,
    ) -> tuple[str, tuple[Any, str | None] | None, int]:
        extract_raw_fn = _resolve_facade("_extract_raw_lookup_request", _extract_raw_lookup_request)
        has_deliverable_fn = _resolve_facade(
            "_actions_have_deliverable_content", _actions_have_deliverable_content
        )
        first_actions, first_folded = self._parse_chat_actions(
            ctx, generated, tier=tier, allow_search_req=True
        )
        if first_actions.bili_lookup is None and not first_actions.search_query:
            raw_bili_mode, had_raw_lookup = extract_raw_fn(generated)
            if not (had_raw_lookup and not has_deliverable_fn(first_actions)):
                return generated, (first_actions, first_folded), tier
            ctx.payload.pop("web_search_available", None)
            ctx.payload.pop("web_search_requested", None)
            ctx.payload.pop("bili_lookup_available", None)
            ctx.payload.pop("bili_lookup_requested", None)
            ctx.payload.pop("bili_lookup_owner_browse", None)
            ctx.payload.pop("bili_watch_available", None)
            if raw_bili_mode == "watch_video":
                ctx.payload["bili_watch_status"] = (
                    "invalid_bvid" if ctx.bili_watch_available else "unavailable"
                )
            ctx.payload["interaction_chains"] = {}
            await self.sessions.invalidate_chains(ctx.message)
            generated = await self._generate_chat_once(
                ctx, chat_route, scenario=scenario, batch=batch
            )
            await self._message_guard(ctx)
            return generated, None, tier
        ctx.payload.pop("web_search_available", None)
        ctx.payload.pop("web_search_requested", None)
        ctx.payload.pop("bili_lookup_available", None)
        ctx.payload.pop("bili_lookup_requested", None)
        ctx.payload.pop("bili_lookup_owner_browse", None)
        ctx.payload.pop("bili_watch_available", None)

        allow_hop2_watch = False
        if first_actions.bili_lookup is not None:
            if first_actions.bili_lookup.mode == "watch_video":
                await self._execute_bili_watch(ctx, first_actions.bili_lookup)
                chat_route, tier = self._bump_chat_route_tier(ctx, chat_route, tier)
            else:
                await self._execute_bili_lookup(ctx, first_actions.bili_lookup)
                if ctx.payload.get("bili_lookup_findings"):
                    chat_route, tier = self._bump_chat_route_tier(ctx, chat_route, tier)
                    if ctx.bili_watch_available:
                        allow_hop2_watch = True
                        ctx.payload["bili_lookup_available"] = True
                        ctx.payload["bili_watch_available"] = True
        else:
            sanitize_query_fn = _resolve_facade(
                "sanitize_model_search_query", sanitize_model_search_query
            )
            try:
                clean_model_query = sanitize_query_fn(
                    first_actions.search_query,
                    ctx.message,
                    self.s,
                    batch_messages=ctx.members,
                )
            except Rejected as exc:
                clean_model_query = None
                ctx.payload["web_search_status"] = "skipped_query"
                self.record("web_search_skipped_query")
                await self.store.runtime.filters.record_generation(
                    ctx.audit_id,
                    web_search={
                        "status": "skipped_query",
                        "trigger": "model",
                        "reason": str(exc),
                    },
                )
            if clean_model_query is not None:
                await self._execute_web_search(ctx, clean_model_query, trigger="model")
            if ctx.payload.get("web_search_findings"):
                chat_route, tier = self._bump_chat_route_tier(ctx, chat_route, tier)

        ctx.payload["interaction_chains"] = {}
        await self.sessions.invalidate_chains(ctx.message)
        generated = await self._generate_chat_once(ctx, chat_route, scenario=scenario, batch=batch)
        await self._message_guard(ctx)
        if not allow_hop2_watch or not generated.lstrip().startswith("{"):
            ctx.payload.pop("bili_lookup_available", None)
            ctx.payload.pop("bili_watch_available", None)
            return generated, None, tier

        second_actions, second_folded = self._parse_chat_actions(
            ctx, generated, tier=tier, allow_search_req=False, allow_bili_watch_only=True
        )
        ctx.payload.pop("bili_lookup_available", None)
        ctx.payload.pop("bili_watch_available", None)
        if (
            second_actions.bili_lookup is not None
            and second_actions.bili_lookup.mode == "watch_video"
        ):
            await self._execute_bili_watch(ctx, second_actions.bili_lookup)
            chat_route, tier = self._bump_chat_route_tier(ctx, chat_route, tier)
        else:
            raw_bili_mode, had_raw_lookup = extract_raw_fn(generated)
            if not (had_raw_lookup and not has_deliverable_fn(second_actions)):
                return generated, (second_actions, second_folded), tier
            if raw_bili_mode == "watch_video":
                ctx.payload["bili_watch_status"] = "invalid_bvid"
        ctx.payload["interaction_chains"] = {}
        await self.sessions.invalidate_chains(ctx.message)
        generated = await self._generate_chat_once(ctx, chat_route, scenario=scenario, batch=batch)
        await self._message_guard(ctx)
        return generated, None, tier

    async def _run_chat_generation(self, ctx: TurnContext) -> _TurnGenerationOutcome:
        message = ctx.message
        can_model_search = await self._prepare_lookup_and_search(ctx)
        batch = self.store.groups.active.get(self.store.session_scope(message))
        chat_route, tier = await self._resolve_chat_route(ctx)
        ctx.audio_turn = bool(ctx.audios)
        ctx.audio_event_ids = list(
            dict.fromkeys(
                [
                    *ctx.audio_durations.keys(),
                    *(m.event_id for m in ctx.members if m.audios and m.event_id),
                ]
            )
        )
        is_owner_fn = _resolve_facade("is_persona_owner", is_persona_owner)
        gen_scenario = (
            Scenario.OWNER_PRIVATE
            if message.kind == "private" and is_owner_fn(message, self.s)
            else Scenario.FAST_CHAT
        )
        generated = await self._generate_chat_once(
            ctx, chat_route, scenario=gen_scenario, batch=batch
        )
        await self._message_guard(ctx)
        ctx.allowed_reply = ctx.payload["allowed_reply_ids"]
        pre_parsed: tuple[Any, str | None] | None = None
        if (
            can_model_search or ctx.bili_lookup_available or ctx.bili_watch_available
        ) and generated.lstrip().startswith("{"):
            generated, pre_parsed, tier = await self._maybe_rewrite_with_model_search(
                ctx,
                generated,
                chat_route=chat_route,
                tier=tier,
                scenario=gen_scenario,
                batch=batch,
            )
        ctx.payload.clear()
        ctx.images.clear()
        ctx.audios.clear()
        if generated.lstrip().startswith("{"):
            if pre_parsed is not None:
                actions, folded = pre_parsed
            else:
                actions, folded = self._parse_chat_actions(
                    ctx, generated, tier=tier, allow_search_req=False
                )
            return _TurnGenerationOutcome(actions=actions, folded=folded)
        parse_reply_fn = _resolve_facade("parse_reply", parse_reply)
        parsed = parse_reply_fn(generated, message, self.s, allowed_at_qqs=ctx.allowed_at)
        result = self.output(parsed.text) if parsed.text else ""
        return _TurnGenerationOutcome(result=result, parsed=parsed, meme_tag=parsed.meme_tag)
