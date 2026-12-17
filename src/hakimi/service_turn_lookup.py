"""Phase 4A mixin: web search, URL context grounding, and pre-generation lookup preparation."""

from __future__ import annotations

from typing import Any

from .security import Rejected
from .service_turn_types import (
    _SEARCH_RETHROW_ERRORS,
    TurnContext,
    _build_web_search_audit,
    _callable_supports_kwarg,
    _has_bilibili_lookup_cue,
    _has_bilibili_natural_cue,
    _resolve_facade,
)
from .url_context import extract_readable_urls
from .web_search import (
    explicit_search,
    has_concrete_search_subject,
    natural_search_cue,
    search_query,
)


class _ServiceTurnLookupMixin:
    """Web search execution, URL context reading, and turn lookup capability preparation."""

    async def _execute_web_search(
        self, ctx: TurnContext, clean_query: str, *, trigger: str
    ) -> None:
        message = ctx.message
        controller = self.store.runtime.web_search
        self.store.groups.phase(message, "generating")
        active_batch = self.store.groups.active.get(self.store.session_scope(message))
        ctx.payload["web_search_status"] = "unavailable"
        search_trace: dict[str, Any] = {}
        supports_kwarg_fn = _resolve_facade("_callable_supports_kwarg", _callable_supports_kwarg)
        build_audit_fn = _resolve_facade("_build_web_search_audit", _build_web_search_audit)
        rethrow_errors = _resolve_facade("_SEARCH_RETHROW_ERRORS", _SEARCH_RETHROW_ERRORS)
        try:
            if hasattr(controller, "execute_search"):
                findings = await controller.execute_search(
                    clean_query,
                    ctx.job["subject"],
                    ai=self.ai,
                    before_call=ctx.guard,
                    cancel_event=active_batch.cancel if active_batch else None,
                    plugin_bus=self.plugin_bus,
                    search_trace=search_trace,
                )
            else:
                ai_search_kwargs: dict[str, Any] = {
                    "before_call": ctx.guard,
                    "cancel_event": active_batch.cancel if active_batch else None,
                }
                if supports_kwarg_fn(self.ai.search, "search_trace"):
                    ai_search_kwargs["search_trace"] = search_trace
                findings = await self.ai.search(
                    clean_query,
                    ctx.job["subject"],
                    **ai_search_kwargs,
                )
            if findings and findings.strip() and controller.config.enabled:
                ctx.payload["web_search_findings"] = findings
                ctx.payload["web_search_status"] = "grounded"
                await self.store.runtime.filters.record_generation(
                    ctx.audit_id,
                    diagnostics=search_trace.get("provider_diagnostics"),
                    web_search=build_audit_fn("grounded", trigger, search_trace),
                )
            else:
                if not controller.config.enabled:
                    ctx.payload["web_search_status"] = "disabled"
                self.record("web_search_empty")
                await self.store.runtime.filters.record_generation(
                    ctx.audit_id,
                    diagnostics=search_trace.get("provider_diagnostics"),
                    web_search=build_audit_fn(
                        ctx.payload["web_search_status"],
                        trigger,
                        search_trace,
                        reason="web_search_empty",
                    ),
                )
        except Rejected as exc:
            if str(exc) in rethrow_errors:
                raise
            if str(exc) == "web_search_disabled":
                ctx.payload["web_search_status"] = "disabled"
            diagnostics = exc.provider_diagnostics or search_trace.get("provider_diagnostics")
            self.record("web_search_failed", emit_audit=not diagnostics)
            if diagnostics:
                await self.store.runtime.event(
                    "web_search_failed", "production", diagnostics=diagnostics
                )
            await self.store.runtime.filters.record_generation(
                ctx.audit_id,
                diagnostics=diagnostics,
                web_search=build_audit_fn(
                    ctx.payload["web_search_status"],
                    trigger,
                    search_trace,
                    reason=str(exc),
                ),
            )
        await self._message_guard(ctx)

    async def _execute_url_context(
        self, ctx: TurnContext, urls: list[str], *, context_hint: str = ""
    ) -> None:
        message = ctx.message
        controller = self.store.runtime.web_search
        self.store.groups.phase(message, "generating")
        active_batch = self.store.groups.active.get(self.store.session_scope(message))
        ctx.payload["url_context_status"] = "unavailable"
        read_trace: dict[str, Any] = {}
        supports_kwarg_fn = _resolve_facade("_callable_supports_kwarg", _callable_supports_kwarg)
        build_audit_fn = _resolve_facade("_build_web_search_audit", _build_web_search_audit)
        rethrow_errors = _resolve_facade("_SEARCH_RETHROW_ERRORS", _SEARCH_RETHROW_ERRORS)
        try:
            read_kwargs: dict[str, Any] = {
                "context_hint": context_hint,
                "before_call": ctx.guard,
                "cancel_event": active_batch.cancel if active_batch else None,
            }
            if supports_kwarg_fn(self.ai.read_urls, "read_trace"):
                read_kwargs["read_trace"] = read_trace
            findings = await self.ai.read_urls(
                urls,
                ctx.job["subject"],
                **read_kwargs,
            )
            if findings and findings.strip() and controller.config.enabled:
                ctx.payload["url_context_findings"] = findings
                ctx.payload["url_context_status"] = "grounded"
                await self.store.runtime.filters.record_generation(
                    ctx.audit_id,
                    diagnostics=read_trace.get("provider_diagnostics"),
                    web_search=build_audit_fn("grounded", "url_context", read_trace),
                )
            else:
                if not controller.config.enabled:
                    ctx.payload["url_context_status"] = "disabled"
                else:
                    ctx.payload["url_context_status"] = "unreadable"
                self.record("url_context_empty")
                await self.store.runtime.filters.record_generation(
                    ctx.audit_id,
                    diagnostics=read_trace.get("provider_diagnostics"),
                    web_search=build_audit_fn(
                        "disabled" if not controller.config.enabled else "unavailable",
                        "url_context",
                        read_trace,
                        reason="url_context_empty",
                    ),
                )
        except Rejected as exc:
            if str(exc) in rethrow_errors:
                raise
            code = str(exc)
            if code == "web_search_disabled":
                ctx.payload["url_context_status"] = "disabled"
                audit_status = "disabled"
            elif code in {
                "url_context_unreadable",
                "url_context_retrieval_failed",
                "url_context_not_invoked",
            }:
                ctx.payload["url_context_status"] = "unreadable"
                audit_status = "unavailable"
            else:
                ctx.payload["url_context_status"] = "unavailable"
                audit_status = "unavailable"
            diagnostics = exc.provider_diagnostics or read_trace.get("provider_diagnostics")
            self.record("url_context_failed", emit_audit=not diagnostics)
            if diagnostics:
                await self.store.runtime.event(
                    "url_context_failed", "production", diagnostics=diagnostics
                )
            await self.store.runtime.filters.record_generation(
                ctx.audit_id,
                diagnostics=diagnostics,
                web_search=build_audit_fn(
                    audit_status,
                    "url_context",
                    read_trace,
                    reason=code,
                ),
            )
        await self._message_guard(ctx)

    async def _prepare_lookup_and_search(self, ctx: TurnContext) -> bool:
        message = ctx.message
        allow_lookup = not ctx.sandbox and not self.bot_guard.known_bot(message)
        raw_turn_text = ctx.members[-1].command_text or ctx.members[-1].text
        explicit_web = _resolve_facade("explicit_search", explicit_search)(raw_turn_text)
        natural_web_cue = _resolve_facade("natural_search_cue", natural_search_cue)(raw_turn_text)
        controller = self.store.runtime.web_search
        defer_to_model_search = False
        can_bili_lookup, can_bili_owner, can_bili_watch = self._bili_lookup_capability(
            ctx, allow_lookup=allow_lookup
        )
        has_bili_cue_fn = _resolve_facade("_has_bilibili_lookup_cue", _has_bilibili_lookup_cue)
        bili_cue = can_bili_lookup and not explicit_web and has_bili_cue_fn(raw_turn_text)
        ctx.bili_lookup_available = False
        ctx.bili_lookup_owner_browse = False
        ctx.bili_watch_available = False
        ctx.web_search_model_available = False

        query_name = getattr(ctx.intent, "module_query", None)
        extract_urls_fn = _resolve_facade("extract_readable_urls", extract_readable_urls)
        turn_urls = extract_urls_fn([*ctx.members, message], settings=self.s, limit=2)
        if allow_lookup and query_name in ctx.module_queries and not explicit_web:
            await self._message_guard(ctx)
            outcome = await self.life_engine.query(query_name)
            await self._message_guard(ctx)
            ctx.payload["module_query_result"] = {
                "name": query_name,
                "description": ctx.module_queries[query_name],
                "status": outcome.status,
                "reason": outcome.reason,
                **({"data": outcome.details} if outcome.status == "done" else {}),
            }
        elif bili_cue:
            ctx.bili_lookup_available = True
            ctx.bili_lookup_owner_browse = can_bili_owner
            ctx.bili_watch_available = can_bili_watch
            ctx.payload["bili_lookup_available"] = True
            ctx.payload["bili_lookup_requested"] = True
            if can_bili_owner:
                ctx.payload["bili_lookup_owner_browse"] = True
            if can_bili_watch:
                ctx.payload["bili_watch_available"] = True
        elif (
            turn_urls
            and allow_lookup
            and (not ctx.aff_active or ctx.caps.allow_search)
            and not explicit_web
            and hasattr(self.ai, "read_urls")
        ):
            if not controller.config.enabled:
                ctx.payload["url_context_status"] = "disabled"
            else:
                preview_titles = [
                    str(p.get("title", "")).strip()
                    for p in ctx.previews
                    if isinstance(p, dict) and str(p.get("title", "")).strip()
                ]
                hint = " / ".join(preview_titles[:2]) or raw_turn_text[:160]
                await self._execute_url_context(ctx, turn_urls, context_hint=hint)
        elif (
            allow_lookup
            and (not ctx.aff_active or ctx.caps.allow_search)
            and (explicit_web or getattr(ctx.intent, "need_external_lookup", False))
        ):
            pre_trigger = "explicit" if explicit_web else "gate"
            has_subject_fn = _resolve_facade(
                "has_concrete_search_subject", has_concrete_search_subject
            )
            if not controller.config.enabled:
                ctx.payload["web_search_status"] = "disabled"
                self.record("web_search_disabled")
                await self.store.runtime.filters.record_generation(
                    ctx.audit_id,
                    web_search={"status": "disabled", "trigger": pre_trigger},
                )
            elif (
                not explicit_web
                and (message.kind != "group" or bool(message.addressed))
                and not has_subject_fn(raw_turn_text)
            ):
                defer_to_model_search = True
            else:
                search_query_fn = _resolve_facade("search_query", search_query)
                try:
                    query = search_query_fn(
                        ctx.members[-1],
                        self.s,
                        batch_messages=ctx.members,
                        link_titles=[
                            p["title"]
                            for p in ctx.previews
                            if isinstance(p, dict) and p.get("title")
                        ],
                    )
                except Rejected as exc:
                    query = None
                    ctx.payload["web_search_status"] = "skipped_query"
                    self.record("web_search_skipped_query")
                    await self.store.runtime.filters.record_generation(
                        ctx.audit_id,
                        web_search={
                            "status": "skipped_query",
                            "trigger": pre_trigger,
                            "reason": str(exc),
                        },
                    )
                if query is not None:
                    await self._execute_web_search(ctx, query, trigger=pre_trigger)
        has_bili_natural_fn = _resolve_facade(
            "_has_bilibili_natural_cue", _has_bilibili_natural_cue
        )
        bili_natural_cue = (
            can_bili_lookup
            and not bili_cue
            and not explicit_web
            and "module_query_result" not in ctx.payload
            and has_bili_natural_fn(
                "\n".join(filter(None, (*(m.text for m in ctx.members), raw_turn_text))),
                history=ctx.history,
            )
        )
        if bili_natural_cue:
            ctx.bili_lookup_available = True
            ctx.bili_lookup_owner_browse = can_bili_owner
            ctx.bili_watch_available = can_bili_watch
            ctx.payload["bili_lookup_available"] = True
            if can_bili_owner:
                ctx.payload["bili_lookup_owner_browse"] = True
            if can_bili_watch:
                ctx.payload["bili_watch_available"] = True
        can_model_search = (
            allow_lookup
            and (not ctx.aff_active or ctx.caps.allow_search)
            and (message.kind != "group" or bool(message.addressed))
            and "web_search_status" not in ctx.payload
            and "module_query_result" not in ctx.payload
            and controller.config.enabled
        )
        ctx.web_search_model_available = can_model_search
        if can_model_search:
            ctx.payload["web_search_available"] = True
            if not bili_cue and (defer_to_model_search or natural_web_cue):
                ctx.payload["web_search_requested"] = True
        return can_model_search
