"""Phase 2 mixin: neighbour group media, bot nearby screening, image recall, and turn files."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import re
import time
from collections import OrderedDict

from .media_turn import PRIOR_AUDIO_REF_RE, PRIOR_IMAGE_REF_RE, recall_historical_images
from .models import Message
from .security import Rejected
from .service_turn_types import (
    _BOT_NEARBY_SAFETY_REJECTIONS,
    _BOT_NEARBY_SCREEN_CACHE_MAX,
    _BOT_NEARBY_SCREEN_CACHE_TTL,
    TurnContext,
    _resolve_facade,
)


class _ServiceTurnMediaMixin:
    """Neighbour media loading, bot nearby screening cache, historical image recall & files."""

    async def _phase_load_media_and_files(self, ctx: TurnContext) -> None:
        ctx.digested_events = {
            match.group(1)
            for entry in ctx.history
            if (match := re.match(r"^\[附图摘要，消息([^：\]]+)：", str(entry.get("text", ""))))
        }
        ctx.current_events = {m.event_id for m in ctx.members}
        if ctx.message.kind == "group" and not ctx.sandbox:
            await self._load_neighbour_group_media(ctx)
        prior_img_re = _resolve_facade("PRIOR_IMAGE_REF_RE", PRIOR_IMAGE_REF_RE)
        if (
            ctx.img_limit > 0
            and not ctx.sandbox
            and not ctx.images
            and prior_img_re.search(ctx.message.text)
        ):
            recall_fn = _resolve_facade("recall_historical_images", recall_historical_images)
            recalled_images, recalled_sources = await recall_fn(
                self,
                ctx.message,
                ctx.members,
                intent=ctx.intent,
                img_limit=ctx.img_limit,
                digested_events=ctx.digested_events,
                current_events=ctx.current_events,
                image_nearby=ctx.image_nearby,
                aff_active=ctx.aff_active,
                caps=ctx.caps,
                recalled_members=ctx.recalled_members,
                neighbour_members=ctx.neighbour_members,
                job_subject=ctx.job["subject"],
                message_guard=ctx.guard,
            )
            if recalled_images:
                ctx.late_images = True
                ctx.image_sources.extend(recalled_sources)
                ctx.images.extend(recalled_images)
                ctx.payload["image_sources"] = ctx.image_sources
        if (
            not ctx.sandbox
            and not self.bot_guard.known_bot(ctx.message)
            and (not ctx.aff_active or ctx.caps.allow_file_read)
        ):
            (
                ctx.file_attachments,
                ctx.file_sources,
                ctx.consumed_file_events,
            ) = await self._load_turn_files(
                ctx.message,
                ctx.members,
                ctx.file_nearby,
                ctx.history_events,
                ctx.current_events,
                recalled_members=ctx.recalled_members,
            )
            await self._message_guard(ctx)
            if ctx.file_sources:
                ctx.payload["file_sources"] = ctx.file_sources
            if ctx.file_attachments:
                await self.ai.screen(
                    {
                        "file_sources": ctx.file_sources,
                        "file_attachments": ctx.file_attachments,
                    },
                    ctx.job["subject"],
                    purpose="source",
                    message=ctx.message,
                    before_call=ctx.guard,
                )
                ctx.payload["file_attachments"] = ctx.file_attachments

        # These sources can invalidate a reply after generation. They are
        # not participants and must not grant attention or reply privileges.
        sources = [*ctx.neighbour_members, *ctx.recalled_members]
        if sources:
            ctx.job.setdefault("_reply_sources", {})["events"] = sorted(
                {ref for m in sources for ref in (m.event_id, *m.quoted_event_ids)}
            )

    def _bot_nearby_screen_cache(self) -> OrderedDict[str, tuple[bool, float]]:
        cache = getattr(self, "_bot_nearby_screen_results", None)
        if cache is None:
            cache = OrderedDict()
            self._bot_nearby_screen_results = cache
        return cache

    def _bot_nearby_screen_key(self, m: Message) -> str:
        raw_snippet = m.text[:160].encode("utf-8", errors="ignore")
        snippet_hash = hashlib.sha256(raw_snippet).hexdigest()[:12]
        return f"{self.store.event_key(m)}:{snippet_hash}"

    def _put_bot_nearby_screen_cache(self, key: str, allowed: bool, now_mono: float) -> None:
        cache = self._bot_nearby_screen_cache()
        cache[key] = (allowed, now_mono)
        cache.move_to_end(key)
        cache_max = _resolve_facade("_BOT_NEARBY_SCREEN_CACHE_MAX", _BOT_NEARBY_SCREEN_CACHE_MAX)
        while len(cache) > cache_max:
            cache.popitem(last=False)

    async def _screen_bot_nearby_messages(self, ctx: TurnContext, message: Message) -> None:
        cache = self._bot_nearby_screen_cache()
        now_mono = _resolve_facade("time", time).monotonic()
        cache_ttl = _resolve_facade("_BOT_NEARBY_SCREEN_CACHE_TTL", _BOT_NEARBY_SCREEN_CACHE_TTL)
        safety_rejections = _resolve_facade(
            "_BOT_NEARBY_SAFETY_REJECTIONS", _BOT_NEARBY_SAFETY_REJECTIONS
        )
        blocked_keys: set[str] = set()
        unscreened: list[tuple[Message, str]] = []
        for m in ctx.filtered_nearby:
            if not self.bot_guard.known_bot(m):
                continue
            cache_key = self._bot_nearby_screen_key(m)
            cached = cache.get(cache_key)
            if cached is not None and (now_mono - cached[1]) < cache_ttl:
                cache.move_to_end(cache_key)
                if not cached[0]:
                    blocked_keys.add(cache_key)
            else:
                if cached is not None:
                    cache.pop(cache_key, None)
                unscreened.append((m, cache_key))

        if unscreened:
            bot_nearby_items = [
                {"sender": self.image_sender(m), "text": m.text[:160]} for m, _ in unscreened
            ]
            try:
                await self.ai.screen(
                    {"nearby_group_context": bot_nearby_items},
                    ctx.job["subject"],
                    purpose="source",
                    message=message,
                    before_call=ctx.guard,
                )
            except Rejected as exc:
                if str(exc) not in safety_rejections:
                    raise
                self.counters["bot_nearby_context_filtered"] += 1
                for _, cache_key in unscreened:
                    blocked_keys.add(cache_key)
                    self._put_bot_nearby_screen_cache(cache_key, False, now_mono)
            else:
                for _, cache_key in unscreened:
                    self._put_bot_nearby_screen_cache(cache_key, True, now_mono)

        if blocked_keys:
            ctx.filtered_nearby = [
                m
                for m in ctx.filtered_nearby
                if not (
                    self.bot_guard.known_bot(m) and self._bot_nearby_screen_key(m) in blocked_keys
                )
            ]
            ctx.neighbour_members[:] = ctx.filtered_nearby

    async def _load_neighbour_group_media(self, ctx: TurnContext) -> None:
        message = ctx.message
        nearby, consumed_events = await asyncio.gather(
            self.store.groups.previous_messages(message, ctx.members, limit=6),
            self.store.groups.consumed_image_events(message),
        )
        ctx.history_events = {item.get("event_id") for item in ctx.history if item.get("event_id")}
        valid_nearby: list[Message] = []
        ctx.file_nearby = []
        for m in nearby:
            if m.event_id in ctx.current_events:
                continue
            # History removes duplicate content, not the boundary imposed by
            # a later incomplete upload. Never reinsert it into the prompt.
            if m.event_id in ctx.history_events and not m.blocks_file_fallback:
                continue
            if not self._neighbour_authorized(m):
                continue
            if self.hot.recalled(m) or await self.recalled([m]):
                continue
            if not self.bot_guard.known_bot(m) and (m.files or m.blocks_file_fallback):
                ctx.file_nearby.append(m)
            if m.event_id not in ctx.history_events:
                valid_nearby.append(m)
        ctx.filtered_nearby = valid_nearby
        ctx.neighbour_members[:] = ctx.filtered_nearby
        await self._screen_bot_nearby_messages(ctx, message)
        ctx.image_nearby = [
            m
            for m in ctx.filtered_nearby
            if not self.bot_guard.known_bot(m)
            and m.event_id not in ctx.digested_events
            and m.event_id not in consumed_events
        ]
        nearby_context = [
            {"sender": self.image_sender(m), "text": m.text[:160]} for m in ctx.filtered_nearby
        ]
        if nearby_context:
            ctx.payload["nearby_group_context"] = nearby_context
        else:
            ctx.payload.pop("nearby_group_context", None)
        selected_neighbour_members: list[Message] = []
        neighbour_images, neighbour_sources = [], []
        if ctx.img_limit > 0 and len(ctx.images) < ctx.img_limit and ctx.image_nearby:
            neighbour_images, neighbour_sources = await self.message_images(
                message,
                [],
                ctx.image_nearby,
                limit=ctx.img_limit - len(ctx.images),
                include_current=False,
                selected_members=selected_neighbour_members,
            )
            if ctx.aff_active and ctx.caps.low_res_images_only and neighbour_images:
                neighbour_images = [
                    dataclasses.replace(i, resolution="low") for i in neighbour_images
                ]
        await self._message_guard(ctx)
        if neighbour_images:
            ctx.late_images = True
            await self.ai.screen(
                {"image_sources": neighbour_sources, "nearby_group_context": nearby_context},
                ctx.job["subject"],
                purpose="source",
                message=message,
                images=[i.gate() for i in neighbour_images],
                before_call=ctx.guard,
            )
            ctx.neighbour_image_events = [
                m.event_id for m in selected_neighbour_members if m.event_id
            ]
            for source in neighbour_sources:
                if "image_number" in source:
                    source = {**source, "image_number": source["image_number"] + len(ctx.images)}
                ctx.image_sources.append(source)
            ctx.images.extend(neighbour_images)
            if neighbour_sources:
                ctx.payload["image_sources"] = ctx.image_sources
        if not ctx.audios and ctx.filtered_nearby:
            await self._load_neighbour_audios(ctx, nearby_context)
        ctx.payload["context_status"].extend(
            {"event_id": m.event_id, "states": m.context_status}
            for m in ctx.filtered_nearby
            if m.context_status
        )

    async def _load_neighbour_audios(
        self, ctx: TurnContext, nearby_context: list[dict[str, str]]
    ) -> None:
        message = ctx.message
        consumed_audio_events = await self.store.groups.consumed_audio_events(message)
        prior_audio_re = _resolve_facade("PRIOR_AUDIO_REF_RE", PRIOR_AUDIO_REF_RE)
        audio_nearby = [
            m
            for m in ctx.filtered_nearby
            if m.audios
            and not self.bot_guard.known_bot(m)
            and m.event_id not in consumed_audio_events
            and (m.user_id == message.user_id or prior_audio_re.search(message.text))
        ]
        if not audio_nearby:
            return
        selected_neighbour_audio_members: list[Message] = []
        (
            neighbour_audios,
            neighbour_audio_sources,
            neighbour_audio_durations,
        ) = await self.message_audios(
            message,
            [],
            audio_nearby,
            include_current=False,
            selected_members=selected_neighbour_audio_members,
        )
        ctx.recalled_members.extend(selected_neighbour_audio_members)
        await self._message_guard(ctx)
        if not neighbour_audios:
            return
        await self.ai.screen(
            {
                "audio_sources": neighbour_audio_sources,
                "nearby_group_context": nearby_context,
            },
            ctx.job["subject"],
            purpose="source",
            message=message,
            audios=[a.gate() for a in neighbour_audios],
            before_call=ctx.guard,
        )
        selected_identities = {
            ref.identity for sm in selected_neighbour_audio_members for ref in sm.audios
        }
        ctx.neighbour_audio_events = [
            m.event_id
            for m in audio_nearby
            if m.event_id
            and (
                m in selected_neighbour_audio_members
                or any(a.identity in selected_identities for a in m.audios)
            )
        ]
        for source in neighbour_audio_sources:
            if "audio_number" in source:
                source = {
                    **source,
                    "audio_number": source["audio_number"] + len(ctx.audios),
                }
            ctx.audio_sources.append(source)
        ctx.audios.extend(neighbour_audios)
        for eid, durs in neighbour_audio_durations.items():
            ctx.audio_durations.setdefault(eid, []).extend(durs)
        if ctx.audio_sources:
            ctx.payload["audio_sources"] = ctx.audio_sources
