"""Phase 5 mixin: post-generation persistence, action finalization, affection, and queuing."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from .memory_compressor import check_memory_text
from .mentions import parse_reply
from .models import Message
from .outgoing import platform_supports_emoji_like, platform_supports_sticker
from .security import Rejected
from .service_turn_types import TurnContext, _resolve_facade, _TurnGenerationOutcome
from .session_manager import apply_audio_memory_tags, session_epoch


class _ServiceTurnFinalizeMixin:
    """Turn finalization, lurk reactions, affection deltas, side effects, digests, and recaps."""

    async def _phase_finalize_turn(self, ctx: TurnContext, outcome: _TurnGenerationOutcome) -> None:
        if outcome.actions is not None:
            await self._finalize_chat_actions_turn(
                ctx, actions=outcome.actions, folded=outcome.folded
            )
            return
        message = ctx.message
        session_epoch_fn = _resolve_facade("session_epoch", session_epoch)
        if await session_epoch_fn(self.sessions, message) != ctx.session["epoch"]:
            await self.store.runtime.filters.update_audit(
                ctx.audit_id, "cancelled", "epoch_changed"
            )
            return
        parsed = outcome.parsed
        result = outcome.result
        meme_tag = outcome.meme_tag
        if parsed is None:
            parse_reply_fn = _resolve_facade("parse_reply", parse_reply)
            parsed = parse_reply_fn(result, message, self.s, allowed_at_qqs=ctx.allowed_at)
            result, meme_tag = parsed.text, parsed.meme_tag
        if not result and not (meme_tag and meme_tag in self.memes.labels):
            await self.store.runtime.filters.update_audit(ctx.audit_id, "cancelled", "empty_reply")
            return
        update = (
            await ctx.aff.apply_turn_delta(message, 0, sandbox_mode=ctx.sandbox)
            if ctx.aff_active and message.user_id not in ctx.silent_poke_settled_users
            else None
        )
        if update is not None and update.blacklisted_now:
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
            return
        sticker_supported_fn = _resolve_facade(
            "platform_supports_sticker", platform_supports_sticker
        )
        await self.store.enqueue_reply(
            ctx.job["id"],
            message,
            self.output(result) if result else "",
            session_epoch=ctx.session["epoch"],
            meme_tag=meme_tag,
            meme_eligible=ctx.public and sticker_supported_fn(self, message),
            participants=ctx.members if len(ctx.members) > 1 else None,
            segments=parsed.segments,
            allowed_at_qqs=ctx.allowed_at,
            audit_id=ctx.audit_id,
            consumed_image_events=ctx.neighbour_image_events,
            consumed_file_events=ctx.consumed_file_events,
        )
        if not ctx.sandbox and result:
            self._record_owner_turn_recap(message, result)
        await self.store.runtime.filters.update_audit(ctx.audit_id, "queued")

    async def _maybe_enqueue_lurk_emoji(self, ctx: TurnContext) -> None:
        message = ctx.message
        emoji_supported_fn = _resolve_facade(
            "platform_supports_emoji_like", platform_supports_emoji_like
        )
        if (
            ctx.sandbox
            or not emoji_supported_fn(self, message)
            or message.kind != "group"
            or message.invites_group_review
            or self.bot_guard.known_bot(message)
            or (ctx.aff_active and not ctx.caps.allow_emoji_like)
        ):
            return
        r_score = getattr(ctx.intent, "reply_score", None)
        r_thresh = getattr(ctx.intent, "reply_threshold", None)
        if not (
            isinstance(r_score, (int, float))
            and isinstance(r_thresh, (int, float))
            and max(0.20, r_thresh * 0.55) <= r_score < r_thresh
        ):
            return
        scope_key = self.store.session_scope(message)
        now_ts = _resolve_facade("time", time).time()
        if now_ts - self._lurk_react_at.get(scope_key, 0.0) < 180:
            return
        emoji_id = self._pick_lurk_emoji(ctx.members)
        target_id = next(
            (
                m.event_id
                for m in reversed(ctx.members)
                if re.fullmatch(r"-?[0-9]{1,30}", m.event_id)
            ),
            None,
        )
        if not (emoji_id and target_id):
            return
        self._lurk_react_at[scope_key] = now_ts
        if len(self._lurk_react_at) > 1024:
            self._lurk_react_at.pop(next(iter(self._lurk_react_at)))
        await self.store.enqueue_reply(
            ctx.job["id"],
            message,
            "",
            session_epoch=ctx.session["epoch"],
            participants=ctx.members,
            allowed_at_qqs=set(),
            audit_id=ctx.audit_id,
            actions={
                "abstain": True,
                "bubbles": [],
                "anchor": {"reply_id": target_id, "mentions": []},
                "sticker": {"label": None, "timing": "after_text"},
                "image_digest": None,
                "emoji_like": emoji_id,
                "poke_qq": None,
                "save_meme_label": None,
                "set_longnick": None,
                "folded": None,
                "watermark": ctx.watermark,
                "source_ids": [m.event_id for m in ctx.members],
                "public": True,
            },
            consumed_image_events=[],
            consumed_file_events=[],
        )
        await self.store.runtime.filters.update_audit(ctx.audit_id, "queued")

    async def _apply_actions_affection(
        self,
        ctx: TurnContext,
        actions: Any,
        *,
        folded: str | None,
    ) -> tuple[bool, list[str], str | None]:
        message = ctx.message
        aff_targets = self._select_affection_targets(message, ctx.members, actions)
        has_social_response = (not actions.abstain) or bool(actions.emoji_like or actions.poke_qq)
        blacklisted_hits: list[tuple[Message, Any]] = []
        if ctx.aff_active:
            for aff_target, aff_delta, aff_reason in aff_targets:
                if aff_target.user_id in ctx.silent_poke_settled_users:
                    continue
                if has_social_response:
                    upd = await ctx.aff.apply_turn_delta(
                        aff_target,
                        aff_delta,
                        sandbox_mode=ctx.sandbox,
                        daily_first_bonus=True,
                        reason=aff_reason,
                    )
                elif aff_delta < 0:
                    upd = await ctx.aff.apply_turn_delta(
                        aff_target,
                        aff_delta,
                        sandbox_mode=ctx.sandbox,
                        daily_first_bonus=False,
                        reason=aff_reason,
                    )
                else:
                    upd = None
                if upd and upd.blacklisted_now:
                    await self._alert_affection_blacklisted(aff_target, upd)
                    blacklisted_hits.append((aff_target, upd))
        farewell_bypass = any(
            t.user_id == message.user_id and t.platform == message.platform
            for t, _ in blacklisted_hits
        )
        farewell_bypass_user_ids = sorted({t.user_id for t, _ in blacklisted_hits})
        if blacklisted_hits:
            first_bl_target, first_bl_upd = blacklisted_hits[0]
            if not actions.anchor.reply_id and first_bl_target.event_id in ctx.allowed_reply:
                actions.anchor.reply_id = first_bl_target.event_id
            if actions.abstain or not any(b.strip() for b in actions.bubbles):
                actions.abstain = False
                actions.bubbles = [first_bl_upd.farewell_message or ctx.aff.config.farewell_message]
                actions.sticker.label = None
                actions.emoji_like = None
                actions.poke_qq = None
                actions.voice_text = None
                actions.sing_song = None
                actions.sing_segment = None
                actions.doodle_spec = None
                folded = None
        return farewell_bypass, farewell_bypass_user_ids, folded

    async def _run_post_action_side_effects(self, ctx: TurnContext, actions: Any) -> None:
        message = ctx.message
        sticker_supported_fn = _resolve_facade(
            "platform_supports_sticker", platform_supports_sticker
        )
        if (
            sticker_supported_fn(self, message)
            and actions.save_meme_label
            and not self.bot_guard.known_bot(message)
        ):
            await self._auto_save_meme(
                message,
                [
                    *(m for m in ctx.neighbour_members if not self.bot_guard.known_bot(m)),
                    *ctx.members,
                ],
                actions.save_meme_label,
            )
        if (
            actions.set_longnick
            and ctx.verified_owner_turn
            and (registry := getattr(self, "modules", None)) is not None
            and hasattr(registry, "supports_presence_for")
            and registry.supports_presence_for(message.platform)
            and hasattr(registry, "apply_presence")
        ):
            try:
                await registry.apply_presence(
                    actions.set_longnick,
                    kind="chat",
                    platform=message.platform,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    async def _enqueue_abstain_or_audit(
        self,
        ctx: TurnContext,
        actions: Any,
        *,
        allow_text_card: bool,
        farewell_bypass: bool,
        farewell_bypass_user_ids: list[str],
    ) -> None:
        message = ctx.message
        emoji_supported_fn = _resolve_facade(
            "platform_supports_emoji_like", platform_supports_emoji_like
        )
        if not ctx.sandbox and (
            (actions.emoji_like and emoji_supported_fn(self, message))
            or (actions.poke_qq and message.platform == "onebot")
        ):
            await self.store.enqueue_reply(
                ctx.job["id"],
                message,
                "",
                session_epoch=ctx.session["epoch"],
                participants=ctx.members,
                allowed_at_qqs=ctx.allowed_at,
                audit_id=ctx.audit_id,
                actions={
                    **actions.model_dump(),
                    "bubbles": [],
                    "folded": None,
                    "watermark": ctx.watermark,
                    "source_ids": [m.event_id for m in ctx.members],
                    "public": ctx.public,
                    "allow_text_card": allow_text_card,
                    **({"farewell_bypass_mute": True} if farewell_bypass else {}),
                    **(
                        {"farewell_bypass_user_ids": farewell_bypass_user_ids}
                        if farewell_bypass_user_ids
                        else {}
                    ),
                },
                consumed_image_events=ctx.neighbour_image_events,
                consumed_file_events=ctx.consumed_file_events,
            )
            await self.store.runtime.filters.update_audit(ctx.audit_id, "queued")
            return
        if ctx.gen_trace.get("chain_invalidate"):
            await self.sessions.invalidate_chains(message)
        await self.store.runtime.filters.update_audit(ctx.audit_id, "abstained", "model_abstain")

    async def _sanitize_and_annotate_media_digests(self, ctx: TurnContext, actions: Any) -> None:
        message = ctx.message
        check_mem_fn = _resolve_facade("check_memory_text", check_memory_text)
        if not actions.image_digest:
            actions.image_digest = next(
                (
                    v["local_sticker_label"]
                    for v in ctx.image_sources
                    if v.get("local_sticker_label")
                ),
                None,
            )
        if actions.image_digest:
            check_mem_fn(actions.image_digest, self.s)
        if actions.audio_gist:
            try:
                check_mem_fn(actions.audio_gist, self.s)
            except Rejected:
                actions.audio_gist = None
        if (
            not ctx.sandbox
            and actions.audio_gist
            and (ctx.audio_event_ids or (ctx.audio_turn and message.event_id))
        ):
            await self.sessions.annotate_audio_gist(
                message,
                ctx.audio_event_ids,
                actions.audio_gist,
                fallback_event_id=message.event_id or None,
                durations=ctx.audio_durations,
                expected_epoch=ctx.session["epoch"],
            )

    def _record_actions_owner_recap(
        self, ctx: TurnContext, actions: Any, folded: str | None
    ) -> None:
        recap_message = ctx.message
        if ctx.audio_turn:
            msg_durs = ctx.audio_durations.get(ctx.message.event_id) or [
                d for ds in ctx.audio_durations.values() for d in ds
            ]
            apply_tags_fn = _resolve_facade("apply_audio_memory_tags", apply_audio_memory_tags)
            recap_message = ctx.message.model_copy(
                update={"text": apply_tags_fn(ctx.message.text, msg_durs, gist=actions.audio_gist)}
            )
        song_recap = ""
        if actions.sing_song:
            seg = getattr(actions, "sing_segment", None)
            song_recap = (
                f"[唱歌] {actions.sing_song}（{seg}）" if seg else f"[唱歌] {actions.sing_song}"
            )
        reply_text = (
            " ".join(b.strip() for b in actions.bubbles if b.strip())
            or (folded or "")
            or (actions.voice_text or "")
            or song_recap
            or ("[随手涂鸦]" if getattr(actions, "doodle_spec", None) else "")
        )
        self._record_owner_turn_recap(recap_message, reply_text)

    async def _finalize_chat_actions_turn(
        self,
        ctx: TurnContext,
        *,
        actions: Any,
        folded: str | None,
    ) -> None:
        message = ctx.message
        farewell_bypass, farewell_bypass_user_ids, folded = await self._apply_actions_affection(
            ctx, actions, folded=folded
        )
        if not ctx.sandbox and not actions.abstain and not farewell_bypass:
            await self._run_post_action_side_effects(ctx, actions)
        allow_text_card = not ctx.aff_active or ctx.caps.allow_text_card
        if actions.abstain:
            await self._enqueue_abstain_or_audit(
                ctx,
                actions,
                allow_text_card=allow_text_card,
                farewell_bypass=farewell_bypass,
                farewell_bypass_user_ids=farewell_bypass_user_ids,
            )
            return
        await self._sanitize_and_annotate_media_digests(ctx, actions)
        chain_commit = ctx.gen_trace.get("chain_commit")
        await self.store.enqueue_reply(
            ctx.job["id"],
            message,
            "\n".join(actions.bubbles),
            session_epoch=ctx.session["epoch"],
            participants=ctx.members,
            allowed_at_qqs=ctx.allowed_at,
            audit_id=ctx.audit_id,
            actions={
                **actions.model_dump(),
                "folded": folded,
                "watermark": ctx.watermark,
                "source_ids": [m.event_id for m in ctx.members],
                "public": ctx.public,
                "allow_text_card": allow_text_card,
                **(
                    {"explicit_voice": ctx.explicit_voice_bypass}
                    if (actions.voice_text or actions.sing_song)
                    else {}
                ),
                **({"farewell_bypass_mute": True} if farewell_bypass else {}),
                **(
                    {"farewell_bypass_user_ids": farewell_bypass_user_ids}
                    if farewell_bypass_user_ids
                    else {}
                ),
                **(
                    {
                        "chain_commit": {
                            **chain_commit,
                            "source_ids": [m.event_id for m in ctx.members],
                        }
                    }
                    if chain_commit
                    else {}
                ),
            },
            consumed_image_events=ctx.neighbour_image_events,
            consumed_file_events=ctx.consumed_file_events,
        )
        if ctx.neighbour_audio_events:
            await self.store.groups.mark_audios_consumed(message, ctx.neighbour_audio_events)
        if not ctx.sandbox and not actions.abstain and not farewell_bypass:
            # A fast rejection can enqueue a follow-up. Commit the main reply
            # first so a cancelled turn cannot start work or reorder feedback.
            if actions.trigger_action and ctx.verified_owner_turn:
                self._spawn_owner_chat_action(
                    actions.trigger_action,
                    context_message=message,
                    context_members=ctx.members,
                    reply_epoch=ctx.session["epoch"],
                )
            self._record_actions_owner_recap(ctx, actions, folded)
        await self.store.runtime.filters.update_audit(ctx.audit_id, "queued")

    def _record_owner_turn_recap(self, message: Message, reply_text: str) -> None:
        memory_hub = getattr(self, "memory_hub", None)
        if memory_hub is not None and hasattr(memory_hub, "record_turn_recap"):
            memory_hub.record_turn_recap(message, reply_text)
