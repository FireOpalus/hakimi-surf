"""Phase 4B mixin: Bilibili video turns, chat lookup, and on-demand video watch."""

from __future__ import annotations

import re
import time
from typing import Any

from hakimi_plugin_sdk.bili_common import RANKING_RID_NAMES, extract_bvid, resolve_ranking_rid

from .attention import can_watch_video
from .models import MAX_REPLY_WINDOW_SECONDS, Video
from .outbound_actions import BILI_LOOKUP_OWNER_MODES, BiliLookup, parse_bili_watch_query
from .output_links import filter_reply_links
from .security import Rejected, clean_text, configured_secrets, safe_output
from .service_turn_types import (
    _SEARCH_RETHROW_ERRORS,
    TurnContext,
    _callable_supports_kwarg,
    _extract_bvid_page,
    _resolve_facade,
    _sanitize_bili_lookup_items,
)
from .session_manager import session_epoch
from .work_usage import model_work


class _ServiceTurnBiliMixin:
    """Bilibili direct video turn, capability check, lookup, and watch execution."""

    async def _resolve_turn_bvid(self, ctx: TurnContext) -> str | None:
        message = ctx.message
        is_watch_cmd = bool(re.search(r"(?:^|\s)/watch-video(?:\s|$)", ctx.direct))
        can_watch_fn = _resolve_facade("can_watch_video", can_watch_video)
        allow_video = (
            not ctx.sandbox
            and not self.modules.inactive_reason("bilibili_surf")
            and not self.bot_guard.known_bot(message)
            and can_watch_fn(message, ctx.members)
            and (
                not ctx.aff_active
                or (ctx.caps.allow_video_watch if is_watch_cmd else ctx.caps.allow_bili_summary)
            )
        )
        if not allow_video:
            return None
        extract_bvid_fn = _resolve_facade("extract_bvid", extract_bvid)
        bvid = message.video_ids[0] if message.video_ids else extract_bvid_fn(message.text)
        if (bvid or message.short_urls) and self.video_watch.config.enabled:
            await self.store.groups.begin_video(message)
        if not bvid and message.short_urls:
            bvid = await self.bili.resolve_short(message.short_urls[0])
        return bvid

    def _bili_lookup_capability(
        self, ctx: TurnContext, *, allow_lookup: bool
    ) -> tuple[bool, bool, bool]:
        message = ctx.message
        if (
            not allow_lookup
            or (ctx.aff_active and not ctx.caps.allow_search)
            or (message.kind == "group" and not bool(message.addressed))
            or "bili_lookup_status" in ctx.payload
            or not bool(getattr(self.s, "bilibili_enabled", False))
        ):
            return False, False, False
        modules = getattr(self, "modules", None)
        if modules is not None and modules.inactive_reason("bilibili_surf"):
            return False, False, False
        watcher = getattr(self, "bili_watcher", None)
        if watcher is None or not (hasattr(watcher, "search") and hasattr(watcher, "trending")):
            return False, False, False
        allow_owner_browse = bool(
            message.kind == "private"
            and not ctx.public
            and ctx.verified_owner_turn
            and hasattr(watcher, "browse")
        )
        can_watch_fn = _resolve_facade("can_watch_video", can_watch_video)
        allow_watch = bool(
            getattr(self, "video_watch", None) is not None
            and getattr(self, "bili", None) is not None
            and hasattr(watcher, "public_material")
            and "bili_watch_status" not in ctx.payload
            and not ctx.direct_video_watched
            and can_watch_fn(message, ctx.members)
            and (not ctx.aff_active or ctx.caps.allow_bili_summary)
        )
        return True, allow_owner_browse, allow_watch

    async def _extend_video_deadline(self, ctx: TurnContext) -> None:
        deadline = min(ctx.message.created_at, ctx.job["created"]) + MAX_REPLY_WINDOW_SECONDS
        # An interrupted turn may be requeued after a restart changed the chat TTL.
        ctx.job.setdefault("_chat_expires", ctx.job["expires"])
        async with self.store.transaction():
            # A slow link lookup or lock wait can outlast the batch or its persisted job.
            now = _resolve_facade("time", time).time()
            if now >= ctx.job["expires"]:
                raise Rejected("video_watch_invalidated")
            cursor = await self.store.db.execute(
                "UPDATE jobs SET expires=? WHERE id=? AND status='working' AND expires>?",
                (deadline, ctx.job["id"], now),
            )
            if cursor.rowcount != 1:
                raise Rejected("video_watch_invalidated")
        ctx.job["expires"] = deadline

    async def _execute_bili_watch(self, ctx: TurnContext, lookup: BiliLookup) -> None:
        message = ctx.message
        self.store.groups.phase(message, "generating")
        ctx.payload["bili_watch_status"] = "unavailable"
        parse_watch_fn = _resolve_facade("parse_bili_watch_query", parse_bili_watch_query)
        parsed_ref = parse_watch_fn(lookup.query)
        if parsed_ref is None:
            ctx.payload["bili_watch_status"] = "invalid_bvid"
            await self._message_guard(ctx)
            return
        bvid, page = parsed_ref
        await self._message_guard(ctx)
        watcher = getattr(self, "bili_watcher", None)
        bili = getattr(self, "bili", None)
        video_watch = getattr(self, "video_watch", None)
        if (
            watcher is None
            or bili is None
            or video_watch is None
            or not hasattr(watcher, "public_material")
            or (ctx.aff_active and not ctx.caps.allow_bili_summary)
        ):
            return
        if getattr(getattr(video_watch, "config", None), "enabled", False):
            await self.store.groups.begin_video(message)
            await self._extend_video_deadline(ctx)
        rethrow_errors = _resolve_facade("_SEARCH_RETHROW_ERRORS", _SEARCH_RETHROW_ERRORS)
        supports_kwarg_fn = _resolve_facade("_callable_supports_kwarg", _callable_supports_kwarg)
        model_work_fn = _resolve_facade("model_work", model_work)
        secrets_fn = _resolve_facade("configured_secrets", configured_secrets)
        clean_text_fn = _resolve_facade("clean_text", clean_text)
        safe_output_fn = _resolve_facade("safe_output", safe_output)
        filter_links_fn = _resolve_facade("filter_reply_links", filter_reply_links)
        try:
            try:
                video_meta = await bili.video(bvid)
            except Rejected as exc:
                if str(exc) in rethrow_errors or str(exc) in {
                    "bili_account_cooling_down",
                    "bili_account_risk",
                    "bili_cookie_expired",
                    "invalid_bvid",
                }:
                    raise
                video_meta = Video(
                    bvid=bvid,
                    mid="",
                    title="",
                    description="",
                    author="",
                    published_at=0,
                )
            pm_fn = watcher.public_material
            pm_kwargs: dict[str, Any] = {}
            if supports_kwarg_fn(pm_fn, "guard"):
                pm_kwargs["guard"] = ctx.guard
            if supports_kwarg_fn(pm_fn, "page"):
                pm_kwargs["page"] = page
            material = await pm_fn(video_meta, **pm_kwargs)
            if page > 1 and isinstance(material, dict) and "page" not in material:
                material = {**material, "page": page}
            if (
                not ctx.sandbox
                and not self.bot_guard.known_bot(message)
                and hasattr(watcher, "lookup_watched")
            ):
                prior = await watcher.lookup_watched(bvid, message=message)
                if prior and isinstance(material, dict):
                    material = {**material, "patrol_deja_vu": prior}
            with model_work_fn("bili.chat_watch", message.event_id or ctx.job["id"]):
                ctx.job["_watch_started"] = True
                if not ctx.aff_active or ctx.caps.allow_video_watch:
                    analysis = await video_watch.analyze(
                        bvid,
                        material,
                        ctx.job["subject"],
                        "chat",
                        message=message,
                        deep=ctx.deep,
                        force_video=False,
                        guard=ctx.guard,
                    )
                    raw_summary = analysis.text
                    watch_mode = str(getattr(analysis, "mode", "text") or "text")
                    watch_scope = str(
                        getattr(
                            analysis,
                            "material_scope",
                            getattr(analysis, "scope", "metadata_only"),
                        )
                        or "metadata_only"
                    )
                    watch_reason = getattr(analysis, "reason", None)
                else:
                    mat_payload = video_watch.bounded(material, ctx.direct, patrol=False)
                    await self.ai.screen(
                        mat_payload,
                        ctx.job["subject"],
                        purpose="source",
                        budget_lane="chat",
                        message=message,
                        before_call=ctx.guard,
                    )
                    await self._message_guard(ctx)
                    raw_summary = await self.ai.generate(
                        mat_payload,
                        ctx.job["subject"],
                        summary=True,
                        deep=ctx.deep,
                        budget_lane="chat",
                        message=message,
                        before_call=ctx.guard,
                    )
                    watch_mode = "text"
                    watch_scope = str(
                        mat_payload.get("material_scope", "metadata_only") or "metadata_only"
                    )
                    watch_reason = None
            secrets = secrets_fn(self.s)
            raw_title = (
                (material.get("title") if isinstance(material, dict) else None)
                or getattr(video_meta, "title", "")
                or ""
            )
            clean_title = ""
            if isinstance(raw_title, str) and raw_title.strip():
                try:
                    clean_title = safe_output_fn(
                        " ".join(clean_text_fn(raw_title).split()).strip(),
                        secrets,
                        limit=120,
                    )
                except Rejected:
                    clean_title = ""
            filtered_summary = filter_links_fn(str(raw_summary or ""), public=ctx.public)
            cleaned_summary = clean_text_fn(filtered_summary).strip()
            clean_summary = (
                safe_output_fn(cleaned_summary, secrets, limit=1500) if cleaned_summary else ""
            )
            if not clean_summary:
                ctx.payload["bili_watch_status"] = "empty"
                await self._message_guard(ctx)
                return
            clean_mode = (
                safe_output_fn(
                    " ".join(clean_text_fn(watch_mode).split()).strip(), secrets, limit=48
                )
                if watch_mode.strip()
                else "text"
            )
            clean_scope = (
                safe_output_fn(
                    " ".join(clean_text_fn(watch_scope).split()).strip(), secrets, limit=48
                )
                if watch_scope.strip()
                else "metadata_only"
            )
            findings: dict[str, Any] = {
                "bvid": bvid,
                "page": page,
                "title": clean_title,
                "mode": clean_mode,
                "scope": clean_scope,
                "summary": clean_summary,
            }
            if watch_mode == "whisper_queued":
                findings["whisper_queued"] = True
            if watch_reason:
                cleaned_note = " ".join(clean_text_fn(str(watch_reason)).split()).strip()
                if cleaned_note:
                    try:
                        findings["note"] = safe_output_fn(cleaned_note, secrets, limit=64)
                    except Rejected:
                        pass
            ctx.payload["bili_watch_findings"] = findings
            ctx.payload["bili_watch_status"] = (
                "whisper_queued" if watch_mode == "whisper_queued" else "done"
            )
        except Rejected as exc:
            if str(exc) in rethrow_errors:
                raise
            ctx.payload["bili_watch_status"] = str(exc) or "unavailable"
            self.record("bili_watch_failed")
        await self._message_guard(ctx)

    async def _execute_bili_lookup(self, ctx: TurnContext, lookup: BiliLookup) -> None:
        message = ctx.message
        self.store.groups.phase(message, "generating")
        ctx.payload["bili_lookup_status"] = "unavailable"
        watcher = getattr(self, "bili_watcher", None)
        if watcher is None:
            return
        mode = lookup.mode
        owner_modes = _resolve_facade("BILI_LOOKUP_OWNER_MODES", BILI_LOOKUP_OWNER_MODES)
        if mode in owner_modes and not ctx.bili_lookup_owner_browse:
            ctx.payload["bili_lookup_status"] = "owner_private_only"
            return
        query = (lookup.query or "").strip()
        label = ""
        resolve_rid_fn = _resolve_facade("resolve_ranking_rid", resolve_ranking_rid)
        ranking_names = _resolve_facade("RANKING_RID_NAMES", RANKING_RID_NAMES)
        secrets_fn = _resolve_facade("configured_secrets", configured_secrets)
        sanitize_fn = _resolve_facade("_sanitize_bili_lookup_items", _sanitize_bili_lookup_items)
        model_work_fn = _resolve_facade("model_work", model_work)
        rethrow_errors = _resolve_facade("_SEARCH_RETHROW_ERRORS", _SEARCH_RETHROW_ERRORS)
        try:
            if mode == "search_video":
                res = await watcher.search(query, search_type="video", limit=6)
            elif mode == "search_user":
                res = await watcher.search(query, search_type="bili_user", limit=6)
            elif mode == "trending":
                rid = resolve_rid_fn(query) if query else None
                label = (
                    f"{ranking_names.get(rid, str(rid))}分区排行" if rid is not None else "综合热门"
                )
                res = await watcher.trending(rid=rid, limit=8)
            else:
                res = await watcher.browse(mode, media_id=query, limit=8)
            raw_items = (
                res.get("items")
                if isinstance(res, dict) and isinstance(res.get("items"), list)
                else []
            )
            secrets = secrets_fn(self.s)
            cap = 6 if mode in {"search_video", "search_user"} else 8
            sanitized_items = sanitize_fn(raw_items, secrets=secrets, limit=cap)
            if not sanitized_items:
                ctx.payload["bili_lookup_status"] = "empty"
                await self._message_guard(ctx)
                return
            with model_work_fn("bili.chat_lookup", message.event_id or ctx.job["id"]):
                await self.ai.screen(
                    {
                        "bili_lookup_mode": mode,
                        "bili_lookup_query": query,
                        **({"bili_lookup_label": label} if label else {}),
                        "bili_lookup_items": sanitized_items,
                    },
                    ctx.job["subject"],
                    purpose="source",
                    budget_lane="chat",
                    message=message,
                    before_call=ctx.guard,
                )
            ctx.payload["bili_lookup_findings"] = {
                "mode": mode,
                "query": query,
                **({"label": label} if label else {}),
                "items": sanitized_items,
            }
            ctx.payload["bili_lookup_status"] = "grounded"
        except Rejected as exc:
            if str(exc) in rethrow_errors:
                raise
            ctx.payload["bili_lookup_status"] = str(exc) or "unavailable"
            self.record("bili_lookup_failed")
        await self._message_guard(ctx)

    async def _run_bili_video_turn(self, ctx: TurnContext, bvid: str) -> str:
        ctx.direct_video_watched = True
        message = ctx.message
        if self.video_watch.config.enabled:
            await self._extend_video_deadline(ctx)
        deadline = ctx.job["expires"]

        time_mod = _resolve_facade("time", time)
        session_epoch_fn = _resolve_facade("session_epoch", session_epoch)

        async def video_guard():
            if self.modules.inactive_reason("bilibili_surf"):
                raise Rejected("module_disabled")
            if not self.batch_authorized(message, ctx.members) or time_mod.time() >= deadline:
                raise Rejected("video_watch_invalidated")
            if await session_epoch_fn(self.sessions, message) != ctx.session["epoch"]:
                raise Rejected("video_watch_invalidated")

        await video_guard()
        extract_page_fn = _resolve_facade("_extract_bvid_page", _extract_bvid_page)
        page = extract_page_fn(message.text, bvid)
        if page == 1 and ctx.members:
            for member in ctx.members:
                member_page = extract_page_fn(member.text, bvid)
                if member_page > 1:
                    page = member_page
                    break
        video = await self.bili.video(bvid)
        pm_fn = self.bili_watcher.public_material
        pm_kwargs: dict[str, Any] = {"guard": video_guard}
        supports_kwarg_fn = _resolve_facade("_callable_supports_kwarg", _callable_supports_kwarg)
        if supports_kwarg_fn(pm_fn, "page"):
            pm_kwargs["page"] = page
        material = await pm_fn(video, **pm_kwargs)
        if page > 1 and isinstance(material, dict) and "page" not in material:
            material = {**material, "page": page}
        if (
            not ctx.sandbox
            and not self.bot_guard.known_bot(message)
            and hasattr(self.bili_watcher, "lookup_watched")
        ):
            prior = await self.bili_watcher.lookup_watched(bvid, message=message)
            if prior:
                material = {**material, "patrol_deja_vu": prior}
        filter_links_fn = _resolve_facade("filter_reply_links", filter_reply_links)
        ctx.job["_watch_started"] = True
        if not ctx.aff_active or ctx.caps.allow_video_watch:
            analysis = await self.video_watch.analyze(
                bvid,
                material,
                ctx.job["subject"],
                "chat",
                deep=ctx.deep,
                message=message,
                guard=video_guard,
            )
            text = filter_links_fn(analysis.text, public=ctx.public)
        else:
            mat_payload = self.video_watch.bounded(material, ctx.direct, patrol=False)
            await self.ai.screen(
                mat_payload,
                ctx.job["subject"],
                purpose="source",
                budget_lane="chat",
                message=message,
                before_call=video_guard,
            )
            await video_guard()
            summary_text = await self.ai.generate(
                mat_payload,
                ctx.job["subject"],
                summary=True,
                deep=ctx.deep,
                budget_lane="chat",
                message=message,
                before_call=video_guard,
            )
            text = filter_links_fn(summary_text, public=ctx.public)
        # Sources and generated summaries are deliberately excluded from conversation memory.
        return self.output(text)
