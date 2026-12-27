"""Phase 4A mixin: web search, URL context grounding, and pre-generation lookup preparation."""

from __future__ import annotations

import dataclasses
from typing import Any

from hakimi_plugin_sdk.x_tweet import (
    X_TWEET_PROVIDERS,
    XTweetRef,
    normalize_x_media_url,
    parse_x_tweet_url,
)

from .link_preview import preview_links, sanitize_previews_for_prompt
from .media import ImageLoader
from .models import ImageRef
from .output_links import fact_text
from .security import Rejected, configured_secrets, safe_output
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
    SearchRequest,
    direct_search_text,
    explicit_search,
    has_concrete_search_subject,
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

    async def _load_x_tweet_images(
        self, ctx: TurnContext, entries: list[dict[str, Any]]
    ) -> list[Any]:
        remaining_slots = max(0, int(ctx.img_limit) - len(ctx.images))
        if (
            remaining_slots <= 0
            or not getattr(self.s, "images_enabled", False)
            or getattr(self, "images", None) is None
        ):
            return []
        existing_urls = {
            ref.url
            for m in (*ctx.members, ctx.message)
            for ref in getattr(m, "images", ()) or ()
            if getattr(ref, "url", "")
        }
        refs: list[ImageRef] = []
        seen: set[str] = set()
        cap = min(2, remaining_slots)
        for entry in entries:
            raw_urls = entry.get("x_media_urls")
            if not isinstance(raw_urls, list):
                continue
            for raw_url in raw_urls:
                clean_url = normalize_x_media_url(raw_url)
                if not clean_url or clean_url in seen or clean_url in existing_urls:
                    continue
                seen.add(clean_url)
                refs.append(ImageRef(url=clean_url, origin="推文配图", is_card_preview=True))
                if len(refs) >= cap:
                    break
            if len(refs) >= cap:
                break
        if not refs:
            return []
        try:
            if hasattr(self.images, "load_results"):
                loaded = await self.images.load_results(
                    refs,
                    **(
                        {"scope": self.store.session_scope(ctx.message)}
                        if isinstance(self.images, ImageLoader)
                        else {}
                    ),
                )
            elif hasattr(self.images, "load"):
                loaded = await self.images.load(refs)
            else:
                return []
        except Exception:
            return []
        tweet_images = [img for img in loaded if img is not None][:remaining_slots]
        if ctx.aff_active and ctx.caps.low_res_images_only and tweet_images:
            tweet_images = [dataclasses.replace(i, resolution="low") for i in tweet_images]
        return tweet_images

    async def _resolve_x_tweet_urls(
        self, ctx: TurnContext, x_refs: list[tuple[str, XTweetRef]]
    ) -> tuple[str, list[str], str, str]:
        """Resolve X/Twitter status URLs via `web_tools.preview` (FixTweet/VxTwitter).

        Returns `(rendered_findings, unresolved_urls, provider_name, blocked_reason)`.
        """
        by_tweet_id: dict[str, dict[str, Any]] = {}
        for preview in ctx.previews:
            if (
                isinstance(preview, dict)
                and isinstance(preview.get("x_tweet_id"), str)
                and preview.get("x_tweet_id")
                and isinstance(preview.get("x_summary"), str)
                and preview.get("x_summary")
            ):
                by_tweet_id.setdefault(preview["x_tweet_id"], preview)

        missing_urls = [url for url, ref in x_refs if ref.tweet_id not in by_tweet_id]
        if missing_urls:
            preview_fn = _resolve_facade("preview_links", preview_links)
            try:
                fetched = await preview_fn(
                    "",
                    getattr(self, "preview_slots", None),
                    budget_seconds=5.0,
                    plugin_bus=getattr(self, "plugin_bus", None),
                    extra_urls=missing_urls,
                )
            except Exception:
                fetched = []
            added_any = False
            for item in fetched or ():
                if (
                    isinstance(item, dict)
                    and isinstance(item.get("x_tweet_id"), str)
                    and item.get("x_tweet_id")
                    and isinstance(item.get("x_summary"), str)
                    and item.get("x_summary")
                ):
                    tid = item["x_tweet_id"]
                    if tid not in by_tweet_id:
                        by_tweet_id[tid] = item
                        ctx.previews.append(item)
                        added_any = True
            if added_any:
                prompt_previews = sanitize_previews_for_prompt(ctx.previews, limit=2)
                if prompt_previews:
                    ctx.payload["web_preview_untrusted"] = prompt_previews

        resolved_entries: list[dict[str, Any]] = []
        unresolved_urls: list[str] = []
        seen_ids: set[str] = set()
        for url, ref in x_refs:
            entry = by_tweet_id.get(ref.tweet_id)
            if entry is not None:
                if ref.tweet_id not in seen_ids:
                    seen_ids.add(ref.tweet_id)
                    resolved_entries.append(entry)
            else:
                unresolved_urls.append(url)

        if not resolved_entries:
            return "", unresolved_urls, "", ""

        raw_combined = "\n\n".join(
            str(entry.get("x_summary", "")).strip()
            for entry in resolved_entries
            if str(entry.get("x_summary", "")).strip()
        )
        secrets = configured_secrets(self.s)
        body = safe_output(fact_text(raw_combined), secrets, limit=1200)
        if not body:
            return "", [url for url, _ in x_refs], "", ""
        rendered = f"{body}\n参考页面：x.com"

        tweet_images = await self._load_x_tweet_images(ctx, resolved_entries)
        await self._message_guard(ctx)

        rethrow_errors = _resolve_facade("_SEARCH_RETHROW_ERRORS", _SEARCH_RETHROW_ERRORS)
        if hasattr(self.ai, "screen"):
            try:
                screen_kwargs: dict[str, Any] = {
                    "purpose": "source",
                    "budget_lane": "search",
                    "before_call": ctx.guard,
                }
                if tweet_images:
                    screen_kwargs["images"] = [i.gate() for i in tweet_images]
                await self.ai.screen(
                    {"untrusted_url_context_result": rendered},
                    ctx.job["subject"],
                    **screen_kwargs,
                )
            except Rejected as exc:
                if str(exc) in rethrow_errors:
                    raise
                blocked_ids = {entry.get("x_tweet_id") for entry in resolved_entries}
                ctx.previews = [
                    p
                    for p in ctx.previews
                    if not (isinstance(p, dict) and p.get("x_tweet_id") in blocked_ids)
                ]
                prompt_previews = sanitize_previews_for_prompt(ctx.previews, limit=2)
                if prompt_previews:
                    ctx.payload["web_preview_untrusted"] = prompt_previews
                else:
                    ctx.payload.pop("web_preview_untrusted", None)
                return "", unresolved_urls, "", str(exc)
            await self._message_guard(ctx)

        if tweet_images:
            ctx.late_images = True
            for img in tweet_images:
                ctx.images.append(img)
                ctx.image_sources.append(
                    {
                        "sender": "X 推文配图",
                        "origin": "分享链接 / 推文配图",
                        "image_number": len(ctx.images),
                        "status": "available",
                    }
                )
            ctx.payload["image_sources"] = ctx.image_sources

        provider_raw = str(resolved_entries[0].get("provider") or "").strip().lower()
        provider = provider_raw if provider_raw in X_TWEET_PROVIDERS else "fxtwitter"
        return rendered, unresolved_urls, provider, ""

    async def _prepare_lookup_and_search(self, ctx: TurnContext) -> bool:
        message = ctx.message
        allow_lookup = not ctx.sandbox and not self.bot_guard.known_bot(message)
        anchor = SearchRequest.anchor_member(ctx.members, settings=self.s) or ctx.members[-1]
        raw_turn_text = direct_search_text(anchor)
        explicit_web = ctx.search_request.eligible and _resolve_facade(
            "explicit_search", explicit_search
        )(raw_turn_text)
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
            outcome = await self.life_engine.query(query_name, message=message)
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
                x_refs: list[tuple[str, XTweetRef]] = []
                other_urls: list[str] = []
                for url in turn_urls:
                    ref = parse_x_tweet_url(url)
                    if ref is not None:
                        x_refs.append((url, ref))
                    else:
                        other_urls.append(url)

                x_rendered = ""
                x_provider = ""
                x_blocked_reason = ""
                unresolved_x_urls: list[str] = []
                if x_refs:
                    (
                        x_rendered,
                        unresolved_x_urls,
                        x_provider,
                        x_blocked_reason,
                    ) = await self._resolve_x_tweet_urls(ctx, x_refs)

                remaining_urls = [*other_urls, *unresolved_x_urls]
                build_audit_fn = _resolve_facade("_build_web_search_audit", _build_web_search_audit)
                if remaining_urls:
                    preview_titles = [
                        str(p.get("title", "")).strip()
                        for p in ctx.previews
                        if isinstance(p, dict) and str(p.get("title", "")).strip()
                    ]
                    hint = " / ".join(preview_titles[:2]) or raw_turn_text[:160]
                    await self._execute_url_context(ctx, remaining_urls, context_hint=hint)
                    if x_rendered:
                        existing_findings = str(
                            ctx.payload.get("url_context_findings") or ""
                        ).strip()
                        ctx.payload["url_context_findings"] = (
                            f"{x_rendered}\n\n{existing_findings}"
                            if existing_findings
                            else x_rendered
                        )
                        ctx.payload["url_context_status"] = "grounded"
                elif x_rendered:
                    ctx.payload["url_context_findings"] = x_rendered
                    ctx.payload["url_context_status"] = "grounded"
                    await self.store.runtime.filters.record_generation(
                        ctx.audit_id,
                        web_search=build_audit_fn(
                            "grounded", "url_context", {"provider": x_provider}
                        ),
                    )
                elif x_blocked_reason:
                    ctx.payload["url_context_status"] = "unreadable"
                    self.record("url_context_failed")
                    await self.store.runtime.filters.record_generation(
                        ctx.audit_id,
                        web_search=build_audit_fn(
                            "unavailable",
                            "url_context",
                            {"provider": "fxtwitter"},
                            reason=x_blocked_reason,
                        ),
                    )
        elif (
            allow_lookup
            and ctx.search_request.eligible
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
                and not has_subject_fn(
                    raw_turn_text,
                    message=anchor,
                    settings=self.s,
                    has_images=bool(ctx.images or anchor.images),
                )
            ):
                defer_to_model_search = True
            else:
                search_query_fn = _resolve_facade("search_query", search_query)
                anchor_batch = [
                    m for m in ctx.members if m.user_id == anchor.user_id and not m.forwarded
                ] or [anchor]
                try:
                    query = search_query_fn(
                        anchor,
                        self.s,
                        batch_messages=anchor_batch,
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
            and ctx.search_request.allow_model
            and (not ctx.aff_active or ctx.caps.allow_search)
            and (message.kind != "group" or bool(message.addressed))
            and "web_search_status" not in ctx.payload
            and "module_query_result" not in ctx.payload
            and controller.config.enabled
        )
        ctx.web_search_model_available = can_model_search
        if can_model_search:
            ctx.payload["web_search_available"] = True
            if not bili_cue and (defer_to_model_search or ctx.search_request.natural):
                ctx.payload["web_search_requested"] = True
        return can_model_search
