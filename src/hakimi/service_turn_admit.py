"""Phase 1A mixin: turn admission pre-checks, commands, silent pokes, and message guards."""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

from .affection import LEGACY_AFFECTION_PLATFORMS
from .affection_rules import (
    capabilities_for_score,
    is_inbound_poke_message,
    is_substantive_speech,
)
from .audio_media import is_direct_audio
from .bot_server import is_persona_owner
from .commands import DoodleCommandReply, SingCommandReply
from .group_pipeline import other_mentions, record_line
from .models import Message
from .outgoing import platform_supports_typing, send_platform_typing
from .security import Rejected, authorize
from .service_turn_types import TurnContext, _PreGateOutcome, _resolve_facade
from .session_manager import session_epoch


class _ServiceTurnAdmitMixin:
    """Admission pre-checks, command/affection pre-gates, silent pokes, and message guards."""

    async def _phase_admit_and_screen(
        self, job: dict[str, Any], turn: AsyncExitStack
    ) -> TurnContext | None:
        ctx = await self._admit_turn_prechecks(job, turn)
        if ctx is None:
            return None
        current = await self._load_initial_turn_input(ctx)
        if current is None:
            return None
        if not await self._screen_and_admit_history(ctx, current):
            return None
        return ctx

    async def _admit_turn_prechecks(
        self, job: dict[str, Any], turn: AsyncExitStack
    ) -> TurnContext | None:
        message = Message.model_validate(job["payload"])
        members = [Message.model_validate(m) for m in job.get("batch_messages", [])] or [message]
        for original in members:
            if self.bot_guard.known_bot(original):
                await self.bot_guard.prepare(original)
        if await self.recalled(members):
            return None
        # The conversation lock can outlast a connection. Only this early
        # checkpoint is replayable, before commands, history or paid work.
        paused = self.store.queue.paused_chat_platforms
        if "_platform_epoch" in job and paused and message.platform in paused():
            job["_defer_unstarted"] = True
            return None
        watermark = self.hot.watermark(message)
        time_mod = _resolve_facade("time", time)
        if (
            not self.batch_authorized(message, members)
            or time_mod.time() > job["expires"]
            or self.store.runtime.is_resting_for(message)
        ):
            return None
        # Recheck persisted permits before image downloads, forward RPCs, memory or paid calls.
        if not await self.bot_guard.may_process(message, job["id"]):
            return None
        if message.kind == "private" and is_persona_owner(message, self.s):
            await self.proactive.repair_before_turn(message)
        aff = self.store.runtime.affection
        caps, caps_msg = (
            await aff.capabilities_for_batch(message, members)
            if hasattr(aff, "capabilities_for_batch")
            else (await aff.capabilities_for(message), message)
        )
        legacy_platforms = _resolve_facade("LEGACY_AFFECTION_PLATFORMS", LEGACY_AFFECTION_PLATFORMS)
        aff_active = (
            aff.config.enabled
            and not self.bot_guard.known_bot(caps_msg)
            and (
                caps_msg.platform in legacy_platforms or getattr(self, "identity", None) is not None
            )
        )
        if aff_active and caps.level == 0:
            return None
        pre_gate = await self._check_commands_and_affection_pre_gates(
            job=job,
            message=message,
            members=members,
            watermark=watermark,
            aff=aff,
            caps=caps,
            caps_msg=caps_msg,
            aff_active=aff_active,
        )
        if pre_gate is None:
            return None
        if pre_gate.message is not None:
            message = pre_gate.message
        if pre_gate.members is not None:
            members = pre_gate.members
        if pre_gate.caps_msg is not None:
            caps_msg = pre_gate.caps_msg
        if pre_gate.aff_active is not None:
            aff_active = pre_gate.aff_active
        direct = pre_gate.direct
        deep = pre_gate.deep
        caps = pre_gate.caps
        direct_chat = message.kind == "private" or message.addressed
        if direct_chat and not pre_gate.affection_prob_skip:
            await turn.enter_async_context(self.world_state.experience.chatting())
            if _resolve_facade("platform_supports_typing", platform_supports_typing)(self, message):
                await _resolve_facade("send_platform_typing", send_platform_typing)(self, message)
        img_limit = (
            0
            if (pre_gate.affection_prob_skip or (aff_active and caps.max_images <= 0))
            else (min(2, caps.max_images) if aff_active else 2)
        )
        ctx = TurnContext(
            job=job,
            turn=turn,
            message=message,
            members=members,
            watermark=watermark,
            aff=aff,
            caps=caps,
            caps_msg=caps_msg,
            aff_active=aff_active,
            direct_chat=direct_chat,
            direct=direct,
            deep=deep,
            doodle_requested=pre_gate.doodle_requested,
            img_limit=img_limit,
            affection_prob_skip=pre_gate.affection_prob_skip,
            silent_poke_settled_users=pre_gate.silent_poke_settled_users,
            silent_poke_notices=pre_gate.silent_poke_notices,
            silent_poke_only_turn=pre_gate.silent_poke_only_turn,
        )
        ctx.guard = self._make_message_guard(ctx)
        return ctx

    def _rebuild_batch_after_drop(
        self, original_message: Message, kept_members: list[Message]
    ) -> Message:
        """Re-anchor a group batch message after newly-muted members are dropped."""
        if len(kept_members) == 1:
            return kept_members[0]
        is_owner_fn = _resolve_facade("is_persona_owner", is_persona_owner)
        record_line_fn = _resolve_facade("record_line", record_line)
        non_bot = [m for m in kept_members if not self.bot_guard.known_bot(m)]
        anchor_pool = non_bot or kept_members
        ordinary = [m for m in anchor_pool if not is_owner_fn(m, self.s)]
        anchor = (ordinary or anchor_pool)[-1]
        addressed_msg = next(
            (m for m in kept_members if m.attention_reason == "mention"), None
        ) or next((m for m in kept_members if m.addressed), None)
        attention_reason = addressed_msg.attention_reason if addressed_msg else ""
        if not addressed_msg and any(m.has_possible_alias for m in kept_members):
            attention_reason = "possible_alias"
        kept_event_ids = {m.event_id for m in kept_members}
        event_id = (
            original_message.event_id
            if original_message.event_id in kept_event_ids
            else anchor.event_id
        )

        def _unique(field: str, limit: int) -> list[Any]:
            items: list[Any] = []
            for m in kept_members:
                for value in getattr(m, field):
                    if value not in items:
                        items.append(value)
            return items[:limit]

        return anchor.model_copy(
            update={
                "text": "\n".join(record_line_fn(m) for m in kept_members),
                "command_text": "",
                "event_id": event_id,
                "created_at": min(m.created_at for m in kept_members),
                "addressed": bool(addressed_msg),
                "attention_reason": attention_reason,
                "images": _unique("images", 2),
                "audios": _unique("audios", 64),
                "forward_ids": _unique("forward_ids", 4),
                "video_ids": _unique("video_ids", 5),
                "short_urls": _unique("short_urls", 5),
                "card_urls": _unique("card_urls", 4),
                "context_status": _unique("context_status", 5),
            }
        )

    async def _evaluate_silent_pokes(
        self,
        *,
        job: dict[str, Any],
        message: Message,
        members: list[Message],
        watermark: str,
        aff: Any,
        caps: Any,
        aff_active: bool,
    ) -> tuple[bool, Any, set[str], dict[str, dict[str, Any]], bool, set[tuple[str, str]]]:
        """Settle silent-poke streaks and return (stop, caps, settled, notices, pure, dropped)."""
        substantive_fn = _resolve_facade("is_substantive_speech", is_substantive_speech)
        inbound_poke_fn = _resolve_facade("is_inbound_poke_message", is_inbound_poke_message)
        caps_for_score_fn = _resolve_facade("capabilities_for_score", capabilities_for_score)
        poke_msgs_by_uid: dict[str, list[Message]] = {}
        speech_msg_by_uid: dict[str, Message] = {}
        for m in members:
            if self.bot_guard.known_bot(m):
                continue
            if substantive_fn(m):
                speech_msg_by_uid[m.user_id] = m
            elif inbound_poke_fn(m):
                poke_msgs_by_uid.setdefault(m.user_id, []).append(m)

        if aff_active and hasattr(aff, "clear_silent_poke_streak"):
            for uid, speech_msg in speech_msg_by_uid.items():
                if not aff.is_owner_id(speech_msg.platform, uid):
                    await aff.clear_silent_poke_streak(speech_msg)

        silent_poke_users: list[tuple[str, list[Message]]] = [
            (uid, pokes)
            for uid, pokes in poke_msgs_by_uid.items()
            if uid not in speech_msg_by_uid and not aff.is_owner_id(pokes[-1].platform, uid)
        ]
        any_substantive = bool(speech_msg_by_uid)
        any_owner = any(
            not self.bot_guard.known_bot(m) and aff.is_owner_id(m.platform, m.user_id)
            for m in members
        )
        any_poke = bool(poke_msgs_by_uid)
        is_pure_silent_poke_batch = bool(any_poke and not any_substantive and not any_owner)

        if (
            aff_active
            and getattr(aff.config, "penalize_silent_poke", False) is True
            and silent_poke_users
            and hasattr(aff, "record_silent_poke")
        ):
            settled_users: set[str] = set()
            notices: dict[str, dict[str, Any]] = {}
            updates: list[tuple[Message, Any]] = []
            for uid, u_pokes in silent_poke_users:
                event_keys = [
                    self.store.vault.digest("silent-poke", self.store.event_key(pm))
                    for pm in u_pokes
                ]
                update = await aff.record_silent_poke(
                    u_pokes[-1],
                    count=len(u_pokes),
                    event_keys=event_keys,
                )
                settled_users.add(uid)
                notices[uid] = {
                    "streak": update.silent_poke_streak,
                    "delta": update.delta,
                    "level": update.level,
                    "ignored": update.silent_poke_ignored,
                }
                updates.append((u_pokes[-1], update))

            blacklisted = [(m, u) for m, u in updates if u.blacklisted_now]
            if blacklisted:
                if is_pure_silent_poke_batch:
                    bl_msg, bl_upd = blacklisted[0]
                    await self._enqueue_affection_farewell(
                        job,
                        bl_msg,
                        members,
                        None,
                        watermark,
                        None,
                        bl_upd,
                        farewell_bypass_user_ids=sorted({m.user_id for m, _ in blacklisted}),
                    )
                    for m, u in blacklisted:
                        await self._alert_affection_blacklisted(m, u, farewell_sent=True)
                    return True, caps, settled_users, notices, True, set()
                dropped_pairs: set[tuple[str, str]] = set()
                for m, u in blacklisted:
                    dropped_pairs.add((m.platform, m.user_id))
                    await self._alert_affection_blacklisted(m, u, farewell_sent=False)
                return False, caps, settled_users, notices, False, dropped_pairs

            if is_pure_silent_poke_batch:
                if updates and all(u.silent_poke_ignored for _, u in updates):
                    self.counters["affection_silent_poke_ignored"] += 1
                    return True, caps, settled_users, notices, True, set()
                active_updates = [u for _, u in updates if not u.silent_poke_ignored]
                updated_caps = caps
                if active_updates:
                    best_upd = max(active_updates, key=lambda u: (u.level, u.new_score))
                    updated_caps = caps_for_score_fn(best_upd.new_score, is_owner=False)
                return False, updated_caps, settled_users, notices, True, set()
            return False, caps, settled_users, notices, False, set()

        if aff_active and not caps.allow_poke_inbound and is_pure_silent_poke_batch:
            if getattr(aff.config, "penalize_poke_ignored", False) is True:
                leg_blacklisted: list[tuple[Message, Any]] = []
                targets = [pokes[-1] for _, pokes in silent_poke_users] or [message]
                for target_msg in targets:
                    update = await aff.record_annoyance(target_msg, "poke_ignored")
                    if update.blacklisted_now:
                        leg_blacklisted.append((target_msg, update))
                if leg_blacklisted:
                    bl_msg, bl_upd = leg_blacklisted[0]
                    await self._enqueue_affection_farewell(
                        job,
                        bl_msg,
                        members,
                        None,
                        watermark,
                        None,
                        bl_upd,
                        farewell_bypass_user_ids=sorted({m.user_id for m, _ in leg_blacklisted}),
                    )
                    for m, u in leg_blacklisted:
                        await self._alert_affection_blacklisted(m, u, farewell_sent=True)
            return True, caps, set(), {}, True, set()

        return False, caps, set(), {}, False, set()

    async def _check_commands_and_affection_pre_gates(
        self,
        *,
        job: dict[str, Any],
        message: Message,
        members: list[Message],
        watermark: str,
        aff: Any,
        caps: Any,
        caps_msg: Message,
        aff_active: bool,
    ) -> _PreGateOutcome | None:
        direct_audio_fn = _resolve_facade("is_direct_audio", is_direct_audio)
        is_owner_fn = _resolve_facade("is_persona_owner", is_persona_owner)
        session_epoch_fn = _resolve_facade("session_epoch", session_epoch)
        authorize_fn = _resolve_facade("authorize", authorize)
        has_direct_audio = any(direct_audio_fn(a) for a in message.audios) or any(
            direct_audio_fn(a) for m in members for a in m.audios
        )
        fixed = None if has_direct_audio else await self.command(message)
        if fixed is not None:
            if isinstance(fixed, SingCommandReply):
                epoch = await session_epoch_fn(self.sessions, message)
                public = not (message.kind == "private" and is_owner_fn(message, self.s))
                reply_id_anchor = (
                    message.event_id
                    if message.kind == "group" and re.fullmatch(r"-?[0-9]{1,30}", message.event_id)
                    else None
                )
                await self.store.enqueue_reply(
                    job["id"],
                    message,
                    "\n".join(fixed.bubbles),
                    session_epoch=epoch,
                    participants=members,
                    allowed_at_qqs=set(),
                    actions={
                        "abstain": False,
                        "bubbles": list(fixed.bubbles),
                        "anchor": {"reply_id": reply_id_anchor, "mentions": []},
                        "sticker": {"label": None, "timing": "after_text"},
                        "image_digest": None,
                        "emoji_like": None,
                        "poke_qq": None,
                        "save_meme_label": None,
                        "set_longnick": None,
                        "folded": None,
                        "watermark": watermark,
                        "source_ids": [m.event_id for m in members],
                        "public": public,
                        "allow_text_card": False,
                        "sing_song": fixed.sing_song,
                        "sing_segment": fixed.sing_segment,
                        "explicit_voice": fixed.explicit_voice,
                    },
                )
                return None
            if isinstance(fixed, DoodleCommandReply):
                epoch = await session_epoch_fn(self.sessions, message)
                public = not (message.kind == "private" and is_owner_fn(message, self.s))
                reply_id_anchor = (
                    message.event_id
                    if message.kind == "group" and re.fullmatch(r"-?[0-9]{1,30}", message.event_id)
                    else None
                )
                await self.store.enqueue_reply(
                    job["id"],
                    message,
                    "\n".join(fixed.bubbles),
                    session_epoch=epoch,
                    participants=members,
                    allowed_at_qqs=set(),
                    actions={
                        "abstain": False,
                        "bubbles": list(fixed.bubbles),
                        "anchor": {"reply_id": reply_id_anchor, "mentions": []},
                        "sticker": {"label": None, "timing": "after_text"},
                        "image_digest": None,
                        "emoji_like": None,
                        "poke_qq": None,
                        "save_meme_label": None,
                        "set_longnick": None,
                        "folded": None,
                        "watermark": watermark,
                        "source_ids": [m.event_id for m in members],
                        "public": public,
                        "allow_text_card": False,
                        "doodle_spec": fixed.doodle_spec,
                    },
                )
                return None
            await self.store.enqueue_reply(job["id"], message, self.output(fixed))
            return None
        direct = message.command_text if message.command_text is not None else message.text
        doodle_prefix_pat = (
            r"^(?:/涂鸦|/doodle|" + re.escape(self.s.command_prefix) + r"\s*涂鸦)\s+(.+)$"
        )
        doodle_requested = (
            (not has_direct_audio)
            and not self.bot_guard.known_bot(message)
            and bool(re.match(doodle_prefix_pat, direct.strip(), re.DOTALL | re.IGNORECASE))
        )
        deep_match = re.fullmatch(r"/deep(?:\s+(.*))?", direct, re.DOTALL)
        deep = (
            (not has_direct_audio)
            and deep_match is not None
            and not self.bot_guard.known_bot(message)
        )
        if deep:
            if message.kind != "private" or not is_owner_fn(message, self.s):
                raise Rejected("owner_private_only")
            if not deep_match[1] or not deep_match[1].strip():
                await self.store.enqueue_reply(job["id"], message, "用法：/deep <问题或视频链接>")
                return None
        (
            stop,
            updated_caps,
            settled_users,
            poke_notices,
            pure_turn,
            dropped_pairs,
        ) = await self._evaluate_silent_pokes(
            job=job,
            message=message,
            members=members,
            watermark=watermark,
            aff=aff,
            caps=caps,
            aff_active=aff_active,
        )
        if stop:
            return None
        updated_message: Message | None = None
        updated_members: list[Message] | None = None
        updated_caps_msg: Message | None = None
        updated_aff_active: bool | None = None
        if dropped_pairs:
            kept_members: list[Message] = []
            for m in members:
                if (m.platform, m.user_id) in dropped_pairs:
                    task = self.enrichments.pop(self.store.event_key(m), None)
                    if task is not None and callable(getattr(task, "cancel", None)):
                        task.cancel()
                    poke_notices.pop(m.user_id, None)
                else:
                    kept_members.append(m)
            if not kept_members:
                return None
            message = self._rebuild_batch_after_drop(message, kept_members)
            members = kept_members
            job["subject"] = self.store.subject(message)
            active_batch = self.store.groups.active.get(job["scope"])
            if active_batch is not None:
                active_batch.members[:] = members
            if (
                not self.batch_authorized(message, members)
                or not authorize_fn(message, self.s)
                or not await self.bot_guard.may_process(message, job["id"])
            ):
                return None
            updated_caps, caps_msg = (
                await aff.capabilities_for_batch(message, members)
                if hasattr(aff, "capabilities_for_batch")
                else (await aff.capabilities_for(message), message)
            )
            legacy_platforms = _resolve_facade(
                "LEGACY_AFFECTION_PLATFORMS", LEGACY_AFFECTION_PLATFORMS
            )
            aff_active = (
                aff.config.enabled
                and not self.bot_guard.known_bot(caps_msg)
                and (
                    caps_msg.platform in legacy_platforms
                    or getattr(self, "identity", None) is not None
                )
            )
            if aff_active and updated_caps.level == 0:
                return None
            direct = message.command_text if message.command_text is not None else message.text
            updated_message = message
            updated_members = members
            updated_caps_msg = caps_msg
            updated_aff_active = aff_active
        affection_prob_skip = False
        if (
            aff_active
            and not aff.is_owner_id(caps_msg.platform, caps_msg.user_id)
            and updated_caps.direct_reply_prob < 1.0
        ):
            if message.kind == "private":
                if self._random() > updated_caps.direct_reply_prob:
                    for m in members:
                        task = self.enrichments.pop(self.store.event_key(m), None)
                        if task is not None and callable(getattr(task, "cancel", None)):
                            task.cancel()
                    self.counters["affection_prob_ignored"] += 1
                    return None
            elif message.kind == "group" and message.addressed:
                if self._random() > updated_caps.direct_reply_prob:
                    affection_prob_skip = True
        return _PreGateOutcome(
            direct=direct,
            deep=deep,
            caps=updated_caps,
            affection_prob_skip=affection_prob_skip,
            silent_poke_settled_users=settled_users,
            silent_poke_notices=poke_notices,
            silent_poke_only_turn=pure_turn,
            message=updated_message,
            members=updated_members,
            caps_msg=updated_caps_msg,
            aff_active=updated_aff_active,
            doodle_requested=doodle_requested,
        )

    def _neighbour_bot_allowed(self, message: Message) -> bool:
        """Read-only check whether a known bot message may serve as text-only nearby context."""
        if not self.bot_guard.known_bot(message):
            return False
        may_observe = getattr(self.bot_guard, "may_observe_context", None)
        if callable(may_observe):
            return bool(may_observe(message))
        other_mentions_fn = _resolve_facade("other_mentions", other_mentions)
        authorize_fn = _resolve_facade("authorize", authorize)
        return bool(
            not self.bot_guard.hard_blocked(message)
            and message.kind == "group"
            and not other_mentions_fn(message)
            and authorize_fn(
                message.model_copy(update={"addressed": True}), self.s, _bot_exempt=True
            )
        )

    def _neighbour_authorized(self, message: Message) -> bool:
        """Check whether a nearby/historical message is currently authorized for context."""
        identity = getattr(self, "identity", None)
        if identity is not None and identity.is_muted(message.platform, message.user_id):
            return False
        if _resolve_facade("other_mentions", other_mentions)(message):
            return False
        if self.bot_guard.known_bot(message):
            return self._neighbour_bot_allowed(message)
        candidate = (
            message.model_copy(update={"addressed": True}) if message.kind == "group" else message
        )
        return _resolve_facade("authorize", authorize)(candidate, self.s)

    def _make_message_guard(self, ctx: TurnContext) -> Callable[[], Awaitable[None]]:
        async def _guard() -> None:
            await self._message_guard(ctx)

        return _guard

    async def _message_guard(self, ctx: TurnContext) -> None:
        if await self.recalled([*ctx.members, *ctx.recalled_members, *ctx.neighbour_members]):
            raise Rejected("reply_invalidated")
        authorize_fn = _resolve_facade("authorize", authorize)
        time_mod = _resolve_facade("time", time)
        if (
            not self.batch_authorized(ctx.message, ctx.members)
            or any(
                not self._neighbour_authorized(m) or self.hot.recalled(m)
                for m in ctx.neighbour_members
            )
            or not authorize_fn(ctx.message, self.s)
            or time_mod.time() > ctx.job["expires"]
            or any(
                self.hot.recalled(m) or any(self.hot.recalled(m, r) for r in m.quoted_event_ids)
                for m in ctx.members
            )
        ):
            raise Rejected("reply_invalidated")
        session_epoch_fn = _resolve_facade("session_epoch", session_epoch)
        if await session_epoch_fn(self.sessions, ctx.message) != ctx.session["epoch"]:
            raise Rejected("reply_invalidated")
