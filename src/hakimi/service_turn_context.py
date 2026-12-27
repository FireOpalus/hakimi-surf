"""Phase 3 mixin: concurrent context gathering, affection context, and turn capabilities."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from .bot_server import is_persona_owner
from .doodle import doc_render_doodle_online, doodle_quota_remaining, natural_doodle_cue
from .mentions import valid_at_targets
from .outgoing import platform_supports_full_song, platform_supports_image
from .service_turn_types import TurnContext, _build_silent_poke_hint, _resolve_facade
from .voice_reply import explicit_voice_request


class _ServiceTurnContextMixin:
    """Concurrent context recall, affection payload, owner/voice caps, and @-mention targets."""

    async def _phase_gather_context(self, ctx: TurnContext) -> None:
        message = ctx.message
        is_owner_fn = _resolve_facade("is_persona_owner", is_persona_owner)
        ctx.verified_owner_turn = (
            is_owner_fn(message, self.s)
            and all(is_owner_fn(m, self.s) for m in ctx.members)
            and any(not m.forwarded for m in ctx.members or [message])
        )
        ctx.public = not (message.kind == "private" and is_owner_fn(message, self.s))
        if not ctx.sandbox:
            related_user_ids = [
                *(m.user_id for m in ctx.members),
                *(uid for m in ctx.members for uid in m.mentioned_ids if uid != m.bot_id),
                *(m.user_id for m in ctx.filtered_nearby if not self.bot_guard.known_bot(m)),
                *(str(item.get("user_id", "")) for item in ctx.history[-8:]),
            ]
            is_known_bot = self.bot_guard.known_bot(message)
            now_ts = _resolve_facade("time", time).time()
            ctx_tasks: list[tuple[str, Any]] = [
                (
                    "recall",
                    self.memory_hub.recall_context(
                        message,
                        message.text,
                        mode="chat",
                        recall=getattr(ctx.intent, "need_memory_recall", False),
                        sandbox=ctx.sandbox,
                        related_user_ids=related_user_ids,
                        allow_dual_profile=(not ctx.aff_active or ctx.caps.allow_dual_profile),
                    ),
                )
            ]
            aff_member_order: list[str] = []
            if ctx.aff_active:
                ctx_tasks.append(
                    (
                        "sender_aff",
                        ctx.aff.profile(message.platform, message.user_id, message.sender_nickname),
                    )
                )
                seen_aff_uids: set[str] = set()
                for m in ctx.members:
                    if m.user_id in seen_aff_uids or self.bot_guard.known_bot(m):
                        continue
                    seen_aff_uids.add(m.user_id)
                    aff_member_order.append(m.user_id)
                    if not (m.user_id == message.user_id and m.platform == message.platform):
                        ctx_tasks.append(
                            (
                                f"member_aff:{m.user_id}",
                                ctx.aff.profile(m.platform, m.user_id, m.sender_nickname),
                            )
                        )
            identity = getattr(self, "identity", None)
            if (
                identity is not None
                and not is_known_bot
                and not identity.is_muted(message.platform, message.user_id)
            ):
                ctx_tasks.append(
                    ("l2_tags", identity.get_l2_tags(message.platform, message.user_id))
                )
            if not is_known_bot:
                ctx_tasks.append(
                    ("modules", self.modules.context_data(limit=4, now=now_ts, message=message))
                )
            if not is_known_bot and hasattr(self, "world_state"):
                ctx_tasks.append(
                    ("news", self.world_state.experience.news(message, now_ts, limit=2))
                )
                ctx_tasks.append(("ws_summary", self.world_state.chat_sensor_payload(message)))

            ctx_results = dict(
                zip(
                    (key for key, _ in ctx_tasks),
                    await asyncio.gather(*(coro for _, coro in ctx_tasks)),
                    strict=True,
                )
            )
            ctx.payload.update(ctx_results["recall"])
            self._apply_affection_context(ctx, ctx_results, aff_member_order)
            if "modules" in ctx_results:
                ctx.payload.update({k: v for k, v in ctx_results["modules"].items() if v})
            if ctx_results.get("news"):
                ctx.payload["unshared_world_news"] = ctx_results["news"]
            if ctx_results.get("ws_summary"):
                ctx.payload["world_state_summary"] = ctx_results["ws_summary"]
            self._populate_owner_and_voice_context(ctx)
            await self._populate_doodle_context(ctx)
        self._compute_allowed_at(ctx)

    def _apply_affection_context(
        self,
        ctx: TurnContext,
        ctx_results: dict[str, Any],
        aff_member_order: list[str],
    ) -> None:
        poke_hint_fn = _resolve_facade("_build_silent_poke_hint", _build_silent_poke_hint)
        if ctx.aff_active:
            sender_prof = ctx_results["sender_aff"]
            sender_aff_payload = {
                "score": sender_prof["score"],
                "lv": sender_prof["lv"],
                "tier": sender_prof["tier"],
                "attitude": sender_prof["attitude"],
            }
            if sender_prof.get("is_owner"):
                sender_aff_payload["unique_owner"] = True
            sender_poke = ctx.silent_poke_notices.get(ctx.message.user_id)
            if sender_poke and sender_poke.get("streak", 0) > 0:
                sender_aff_payload["silent_poke_streak"] = int(sender_poke["streak"])
                sender_aff_payload["silent_poke_hint"] = poke_hint_fn(
                    int(sender_poke["streak"]),
                    int(sender_poke.get("delta", 0)),
                )
            ctx.payload["sender_affection"] = sender_aff_payload
            batch_aff: dict[str, dict[str, Any]] = {}
            for uid in aff_member_order:
                m_prof = ctx_results.get(f"member_aff:{uid}", sender_prof)
                entry: dict[str, Any] = {
                    "score": m_prof["score"],
                    "lv": m_prof["lv"],
                    "tier": m_prof["tier"],
                    "attitude": m_prof["attitude"],
                }
                m_poke = ctx.silent_poke_notices.get(uid)
                if m_poke and m_poke.get("streak", 0) > 0:
                    entry["silent_poke_streak"] = int(m_poke["streak"])
                    entry["silent_poke_hint"] = poke_hint_fn(
                        int(m_poke["streak"]),
                        int(m_poke.get("delta", 0)),
                    )
                batch_aff[uid] = entry
            if batch_aff:
                ctx.payload["batch_affection"] = batch_aff
        l2_tags = ctx_results.get("l2_tags")
        if l2_tags:
            sender_aff = dict(ctx.payload.get("sender_affection") or {})
            sender_aff["known_preferences"] = l2_tags
            ctx.payload["sender_affection"] = sender_aff

    def _populate_owner_and_voice_context(self, ctx: TurnContext) -> None:
        message = ctx.message
        if ctx.verified_owner_turn:
            ctx.owner_chat_actions = self._collect_owner_chat_actions()
            if ctx.owner_chat_actions:
                ctx.payload["owner_chat_actions"] = ctx.owner_chat_actions
        voice_supported, _ = self.platform_voice_capability(message)
        voice_aff_ok = (not ctx.aff_active) or ctx.caps.allow_sticker
        explicit_voice_fn = _resolve_facade("explicit_voice_request", explicit_voice_request)
        # A quoted request for speech or music cannot bypass the cooldown.
        # Batch envelopes contain expanded quotes, so only consult members.
        turn_texts = tuple(
            m.command_text if m.command_text is not None else m.text
            for m in ctx.members or [message]
            if not m.forwarded
        )
        ctx.explicit_voice = explicit_voice_fn(*turn_texts)
        explicit_song = self._is_explicit_song_request(*turn_texts)
        song_cue = explicit_song or self._is_natural_song_cue(*turn_texts)
        ctx.explicit_voice_bypass = (ctx.explicit_voice or explicit_song) and (
            message.kind == "private" or ctx.verified_owner_turn
        )
        is_group_msg = message.kind == "group"
        scope = self.store.session_scope(message)
        cooldown_ok = self.voice_reply.can_send_now(
            scope, explicit=ctx.explicit_voice_bypass, is_group=is_group_msg
        )[0]
        is_bot = self.bot_guard.known_bot(message)
        ctx.allow_voice = (
            voice_supported
            and not is_bot
            and voice_aff_ok
            and self.voice_reply.allowed_for_message(message, sandbox=ctx.sandbox)
            and cooldown_ok
        )
        ctx.allow_sing_song = (
            voice_supported
            and not is_bot
            and voice_aff_ok
            and song_cue
            and bool(self.songs.titles)
            and self.voice_reply.allowed_for_song(message, sandbox=ctx.sandbox)
            and cooldown_ok
        )
        if ctx.allow_voice:
            ctx.payload["voice_reply_available"] = True
        if ctx.allow_sing_song:
            ctx.payload["song_catalog"] = self.songs.catalog_entries()
            full_song_fn = _resolve_facade(
                "platform_supports_full_song", platform_supports_full_song
            )
            ctx.payload["song_full_supported"] = full_song_fn(message)

    async def _populate_doodle_context(self, ctx: TurnContext) -> None:
        message = ctx.message
        if (
            ctx.sandbox
            or not bool(getattr(self.s, "doodle_enabled", True))
            or self.bot_guard.known_bot(message)
            or (ctx.aff_active and not ctx.caps.allow_sticker)
        ):
            ctx.allow_doodle = False
            return
        doodle_cue_fn = _resolve_facade("natural_doodle_cue", natural_doodle_cue)
        if not ctx.doodle_requested and not doodle_cue_fn(
            *(m.text for m in ctx.members), message.text
        ):
            ctx.allow_doodle = False
            return
        image_supported_fn = _resolve_facade("platform_supports_image", platform_supports_image)
        if not image_supported_fn(self, message):
            ctx.allow_doodle = False
            return
        if not doc_render_doodle_online(getattr(self, "plugin_bus", None)):
            ctx.allow_doodle = False
            return
        quota_ok, _used, _limit = await doodle_quota_remaining(
            self.store,
            message,
            self.s,
            is_owner_private=(not ctx.public),
        )
        ctx.allow_doodle = bool(quota_ok)
        if ctx.allow_doodle:
            ctx.payload["doodle_available"] = True
            if ctx.doodle_requested:
                ctx.payload["doodle_requested"] = True

    def _compute_allowed_at(self, ctx: TurnContext) -> None:
        message = ctx.message
        context_members = list(ctx.members)
        if message.kind == "group":
            context_members.extend(
                [m for m in ctx.neighbour_members if not self.bot_guard.known_bot(m)]
                if (ctx.images or ctx.audios)
                else []
            )
            for entry in ctx.history:
                if entry.get("role") == "user" and re.fullmatch(
                    r"[1-9][0-9]{0,19}", str(entry.get("user_id", ""))
                ):
                    context_members.append(
                        message.model_copy(
                            update={
                                "user_id": entry["user_id"],
                                "sender_nickname": entry.get("speaker", "")[:80],
                                "text": entry["text"][:8000],
                                "event_id": entry.get("event_id", "history"),
                                "mentioned_ids": [],
                                "command_text": "",
                                "forward_ids": [],
                                "images": [],
                                "files": [],
                                "audios": [],
                            }
                        )
                    )
        valid_at_fn = _resolve_facade("valid_at_targets", valid_at_targets)
        allowed_at = valid_at_fn(message, context_members, self.s, invited_bots=ctx.invited_bots)
        if ctx.sandbox:
            allowed_at = set()
        ctx.allowed_at = allowed_at
        if allowed_at:
            ctx.payload["allowed_at_qqs"] = sorted(allowed_at)
