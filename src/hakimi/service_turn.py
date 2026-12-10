"""Inbound chat turn pipeline mixin for `Service`."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import hashlib
import json
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

from hakimi_plugin_sdk.bili_common import (
    RANKING_RID_NAMES,
    URL_RE,
    extract_bvid,
    extract_url_video_ref,
    resolve_ranking_rid,
)

from .affection import LEGACY_AFFECTION_PLATFORMS
from .affection_rules import (
    capabilities_for_score,
    is_inbound_poke_message,
    is_substantive_speech,
)
from .attention import can_watch_video
from .audio_media import is_direct_audio
from .bot_server import is_persona_owner
from .commands import SingCommandReply
from .gateway import redact_excerpt
from .generation_policy import Scenario
from .group_pipeline import other_mentions, record_line
from .media_turn import PRIOR_AUDIO_REF_RE, PRIOR_IMAGE_REF_RE, recall_historical_images
from .memory_compressor import check_memory_text
from .mentions import parse_reply, valid_at_targets
from .models import Message, Video
from .outbound_actions import (
    BILI_LOOKUP_OWNER_MODES,
    BiliLookup,
    parse_actions,
    parse_bili_watch_query,
)
from .outgoing import (
    platform_supports_emoji_like,
    platform_supports_full_song,
    platform_supports_quick_ack,
    platform_supports_sticker,
    platform_supports_typing,
    send_platform_typing,
)
from .output_links import filter_reply_links
from .routing import RouteDecision
from .security import Rejected, authorize, clean_text, configured_secrets, owner, safe_output
from .session_manager import apply_audio_memory_tags, session_epoch
from .social import owner_target_scope
from .streaming import cancellable
from .url_context import extract_readable_urls
from .vector_codec import supports_kwarg
from .voice_reply import explicit_voice_request
from .web_search import (
    explicit_search,
    has_concrete_search_subject,
    natural_search_cue,
    sanitize_model_search_query,
    search_query,
)
from .work_usage import model_work

_SEARCH_RETHROW_ERRORS = frozenset(
    {
        "reply_invalidated",
        "batch_interrupted",
        "batch_recalled",
        "budget_reservation_exceeded",
    }
)
_BOT_NEARBY_SAFETY_REJECTIONS = frozenset(
    {
        "prompt_injection",
        "content_blocked",
        "invalid_decision",
    }
)
_BOT_NEARBY_SCREEN_CACHE_MAX = 512
_BOT_NEARBY_SCREEN_CACHE_TTL = 360.0
_BILI_BRAND_RE = re.compile(r"(?:[bB]站|哔哩哔哩|bilibili|小破站)", re.IGNORECASE)
_BILI_LOOKUP_VERB_RE = re.compile(
    r"(?:搜|查|找|看(?:一下|一?看|片)|热门|排行|榜单|必看|稍后再看|收藏夹|历史记录|关注|开播|直播|动态|[uU][pP]主|视频)"
)


def _has_bilibili_lookup_cue(text: str) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_BILI_BRAND_RE.search(text) and _BILI_LOOKUP_VERB_RE.search(text))


def _extract_raw_lookup_request(raw_output: str) -> tuple[str | None, bool]:
    """Inspect raw JSON output for an attempted `bili_lookup` or `search_query`."""
    try:
        parsed = json.loads(raw_output)
    except (ValueError, TypeError):
        return None, False
    if not isinstance(parsed, dict):
        return None, False
    raw_bili = parsed.get("bili_lookup")
    raw_bili_mode = (
        raw_bili.get("mode")
        if isinstance(raw_bili, dict) and isinstance(raw_bili.get("mode"), str)
        else None
    )
    raw_sq = parsed.get("search_query")
    has_raw_sq = isinstance(raw_sq, str) and bool(raw_sq.strip())
    return raw_bili_mode, (raw_bili is not None or has_raw_sq)


def _actions_have_deliverable_content(actions: Any) -> bool:
    """Return True if parsed `ChatActions` intentionally abstain or carry user-visible output."""
    if actions.abstain:
        return True
    if any(str(b or "").strip() for b in actions.bubbles):
        return True
    return bool(
        actions.voice_text
        or actions.sing_song
        or (actions.sticker is not None and actions.sticker.label)
        or actions.emoji_like
        or actions.poke_qq
    )


def _sanitize_bili_lookup_items(
    raw_items: list[Any], *, secrets: list[str], limit: int
) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for raw in raw_items[:limit]:
        if not isinstance(raw, dict):
            continue
        clean_item: dict[str, Any] = {}
        for key in (
            "bvid",
            "title",
            "up",
            "author",
            "uname",
            "mid",
            "views",
            "fans",
            "duration",
            "desc",
            "description",
            "text",
            "type",
            "room_id",
            "area",
            "live_status",
            "pubdate",
        ):
            val = raw.get(key)
            if val is None or val == "":
                continue
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                clean_item[key] = val
            elif isinstance(val, str):
                trimmed = " ".join(clean_text(val).split()).strip()
                if not trimmed:
                    continue
                cap = 160 if key in {"desc", "description", "text"} else 80
                try:
                    clean_item[key] = safe_output(trimmed, secrets, limit=cap)
                except Rejected:
                    continue
        if clean_item:
            sanitized.append(clean_item)
    return sanitized


@functools.lru_cache(maxsize=256)
def _supports_kwarg_cached(func_obj: Any, name: str) -> bool:
    """Cached wrapper around canonical `vector_codec.supports_kwarg`."""
    return supports_kwarg(func_obj, name)


def _callable_supports_kwarg(fn: Any, name: str) -> bool:
    """Check whether `fn` accepts keyword `name`, caching by underlying function."""
    target = getattr(fn, "__func__", fn)
    try:
        return _supports_kwarg_cached(target, name)
    except TypeError:
        return supports_kwarg(fn, name)


def _extract_bvid_page(text: str, bvid: str) -> int:
    if not isinstance(text, str) or not text or not bvid:
        return 1
    for raw in URL_RE.findall(text):
        ref = extract_url_video_ref(raw.rstrip("。，）)"))
        if ref is not None and ref[0] == bvid:
            return ref[1]
    return 1


def _build_web_search_audit(
    status: str,
    trigger: str,
    search_trace: dict[str, Any],
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    """Assemble whitelist-only web-search metadata for `decision_audit`."""
    ws_audit: dict[str, Any] = {"status": status, "trigger": trigger}
    if reason is not None:
        ws_audit["reason"] = reason
    for key in ("provider", "fallback", "retried"):
        if search_trace.get(key):
            ws_audit[key] = search_trace[key]
    return ws_audit


def _build_silent_poke_hint(streak: int, delta: int) -> str:
    """Build a per-turn tone hint for silent pokes without altering static prompt prefixes."""
    if delta >= 0:
        return (
            f"对方光戳了你没说话（连续第 {streak} 次，熟人暂未扣分）："
            "可随口短句打趣问对方找你干嘛，绝不提好感度或规则。"
        )
    if streak <= 1:
        return (
            "对方光戳你却不说话（第 1 次，略感烦躁）："
            "用 1 句简短口语嫌弃催对方有事直说、别光手痒乱戳，不要回戳讨好，"
            "绝不提好感度、扣分或规则。"
        )
    return (
        f"对方已连续 {streak} 次只戳你不说话（明显不耐烦）："
        "直接简短嫌弃吐槽再乱戳就不理人了，不要回戳讨好，"
        "绝不提好感度、扣分或规则。"
    )


@dataclasses.dataclass
class _PreGateOutcome:
    direct: str
    deep: bool
    caps: Any
    affection_prob_skip: bool = False
    silent_poke_settled_users: set[str] = dataclasses.field(default_factory=set)
    silent_poke_notices: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    silent_poke_only_turn: bool = False
    message: Message | None = None
    members: list[Message] | None = None
    caps_msg: Message | None = None
    aff_active: bool | None = None


@dataclasses.dataclass
class TurnContext:
    """Mutable per-turn state passed across `_ServiceTurnMixin._handle_message` phases."""

    job: dict[str, Any]
    turn: AsyncExitStack
    message: Message
    members: list[Message]
    watermark: str
    aff: Any
    caps: Any
    caps_msg: Message
    aff_active: bool
    direct_chat: bool
    direct: str
    deep: bool
    img_limit: int = 2
    affection_prob_skip: bool = False
    public: bool = True
    verified_owner_turn: bool = False
    silent_poke_settled_users: set[str] = dataclasses.field(default_factory=set)
    silent_poke_notices: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    silent_poke_only_turn: bool = False

    # Session & payload state
    session: dict[str, Any] = dataclasses.field(default_factory=dict)
    history: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    frozen_relevance: list[str] = dataclasses.field(default_factory=list)
    payload: dict[str, Any] = dataclasses.field(default_factory=dict)
    previews: list[Any] = dataclasses.field(default_factory=list)

    # Media & attachment state
    images: list[Any] = dataclasses.field(default_factory=list)
    image_sources: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    audios: list[Any] = dataclasses.field(default_factory=list)
    audio_sources: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    audio_durations: dict[str, list[float]] = dataclasses.field(default_factory=dict)
    late_images: bool = False
    file_attachments: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    file_sources: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    consumed_file_events: list[str] = dataclasses.field(default_factory=list)

    # Neighbour & recall tracking (referenced dynamically by message_guard)
    neighbour_members: list[Message] = dataclasses.field(default_factory=list)
    recalled_members: list[Message] = dataclasses.field(default_factory=list)
    filtered_nearby: list[Message] = dataclasses.field(default_factory=list)
    image_nearby: list[Message] = dataclasses.field(default_factory=list)
    history_events: set[str] = dataclasses.field(default_factory=set)
    digested_events: set[str] = dataclasses.field(default_factory=set)
    current_events: set[str] = dataclasses.field(default_factory=set)
    neighbour_image_events: list[str] = dataclasses.field(default_factory=list)
    neighbour_audio_events: list[str] = dataclasses.field(default_factory=list)

    # Gatekeeper & admission outputs
    audit_id: str = ""
    module_queries: dict[str, Any] = dataclasses.field(default_factory=dict)
    intent: Any = None
    sandbox: bool = False
    invited_bots: set[str] = dataclasses.field(default_factory=set)
    guard: Callable[[], Awaitable[None]] | None = None

    # Context-gathering outputs
    owner_chat_actions: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    allow_voice: bool = False
    allow_sing_song: bool = False
    explicit_voice: bool = False
    explicit_voice_bypass: bool = False
    allowed_at: set[str] = dataclasses.field(default_factory=set)

    # Generation & finalization state
    allowed_reply: list[str] = dataclasses.field(default_factory=list)
    audio_turn: bool = False
    audio_event_ids: list[str] = dataclasses.field(default_factory=list)
    web_search_model_available: bool = False
    bili_lookup_available: bool = False
    bili_lookup_owner_browse: bool = False
    bili_watch_available: bool = False
    direct_video_watched: bool = False
    gen_trace: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class _TurnGenerationOutcome:
    """Structured output of Phase 4 generation (Bilibili summary, JSON actions, or plain reply)."""

    actions: Any = None
    folded: str | None = None
    result: str = ""
    parsed: Any = None
    meme_tag: str | None = None


class _ServiceTurnMixin:
    """Mixin implementing single-turn chat admission, context assembly, generation, and queuing."""

    def _resonance_scope_for_message(self, message: Message) -> str:
        if message.kind == "group":
            return f"{message.platform}:{message.conversation_id}"
        if message.kind == "private" and is_persona_owner(message, self.s):
            return owner_target_scope(self.s, message.platform) or ""
        return ""

    async def handle_message(self, job: dict):
        message = Message.model_validate(job["payload"])
        async with self.dialogue_scheduler.hold(self.store.session_scope(message)):
            batch = self.store.groups.begin(job)
            try:

                async def run():
                    async with AsyncExitStack() as turn:
                        if message.kind == "private" and is_persona_owner(message, self.s):
                            await turn.enter_async_context(self.owner_dialogue_lock)
                        return await self._handle_message(job, turn)

                return await cancellable(run, batch.cancel)
            except asyncio.CancelledError:
                if batch.cancel.is_set():
                    raise Rejected(
                        "batch_interrupted" if batch.reason == "followup" else "batch_recalled"
                    ) from None
                raise
            finally:
                self.store.groups.active.pop(job["scope"], None)

    async def _handle_message(self, job: dict, turn: AsyncExitStack):
        # Phase 1: Admission, owner verification, affection pre-check, initial media & gatekeeper
        ctx = await self._phase_admit_and_screen(job, turn)
        if ctx is None:
            return

        # Phase 2: Neighbour media, historical image recall & turn file attachments
        await self._phase_load_media_and_files(ctx)

        # Phase 3: Concurrent context gathering (memory recall, affection, L2 tags, modules, world)
        await self._phase_gather_context(ctx)

        # Phase 4: Bilibili video hook OR main generation & controlled web-search rewrite loop
        outcome = await self._phase_generate_turn(ctx)

        # Phase 5: Post-generation persistence, action finalization & enqueueing
        await self._phase_finalize_turn(ctx, outcome)

    # ------------------------------------------------------------------
    # Phase 1: Admission, owner verification, affection pre-check & screen
    # ------------------------------------------------------------------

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
        watermark = self.hot.watermark(message)
        if (
            not self.batch_authorized(message, members)
            or time.time() > job["expires"]
            or self.store.runtime.is_resting_for(message)
        ):
            return None
        # Recheck persisted permits before image downloads, forward RPCs, memory or paid calls.
        if not await self.bot_guard.may_process(message, job["id"]):
            return None
        aff = self.store.runtime.affection
        caps, caps_msg = (
            await aff.capabilities_for_batch(message, members)
            if hasattr(aff, "capabilities_for_batch")
            else (await aff.capabilities_for(message), message)
        )
        aff_active = (
            aff.config.enabled
            and not self.bot_guard.known_bot(caps_msg)
            and (
                caps_msg.platform in LEGACY_AFFECTION_PLATFORMS
                or getattr(self, "identity", None) is not None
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
            if platform_supports_typing(self, message):
                await send_platform_typing(self, message)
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
        non_bot = [m for m in kept_members if not self.bot_guard.known_bot(m)]
        anchor_pool = non_bot or kept_members
        ordinary = [m for m in anchor_pool if not is_persona_owner(m, self.s)]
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
                "text": "\n".join(record_line(m) for m in kept_members),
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
        poke_msgs_by_uid: dict[str, list[Message]] = {}
        speech_msg_by_uid: dict[str, Message] = {}
        for m in members:
            if self.bot_guard.known_bot(m):
                continue
            if is_substantive_speech(m):
                speech_msg_by_uid[m.user_id] = m
            elif is_inbound_poke_message(m):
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
                    updated_caps = capabilities_for_score(best_upd.new_score, is_owner=False)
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
        has_direct_audio = any(is_direct_audio(a) for a in message.audios) or any(
            is_direct_audio(a) for m in members for a in m.audios
        )
        fixed = None if has_direct_audio else await self.command(message)
        if fixed is not None:
            if isinstance(fixed, SingCommandReply):
                epoch = await session_epoch(self.sessions, message)
                public = not (message.kind == "private" and is_persona_owner(message, self.s))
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
            await self.store.enqueue_reply(job["id"], message, self.output(fixed))
            return None
        direct = message.command_text if message.command_text is not None else message.text
        deep_match = re.fullmatch(r"/deep(?:\s+(.*))?", direct, re.DOTALL)
        deep = (
            (not has_direct_audio)
            and deep_match is not None
            and not self.bot_guard.known_bot(message)
        )
        if deep:
            if message.kind != "private" or not is_persona_owner(message, self.s):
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
                or not authorize(message, self.s)
                or not await self.bot_guard.may_process(message, job["id"])
            ):
                return None
            updated_caps, caps_msg = (
                await aff.capabilities_for_batch(message, members)
                if hasattr(aff, "capabilities_for_batch")
                else (await aff.capabilities_for(message), message)
            )
            aff_active = (
                aff.config.enabled
                and not self.bot_guard.known_bot(caps_msg)
                and (
                    caps_msg.platform in LEGACY_AFFECTION_PLATFORMS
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
        )

    def _neighbour_bot_allowed(self, message: Message) -> bool:
        """Read-only check whether a known bot message may serve as text-only nearby context."""
        if not self.bot_guard.known_bot(message):
            return False
        may_observe = getattr(self.bot_guard, "may_observe_context", None)
        if callable(may_observe):
            return bool(may_observe(message))
        return bool(
            not self.bot_guard.hard_blocked(message)
            and message.kind == "group"
            and not other_mentions(message)
            and authorize(message.model_copy(update={"addressed": True}), self.s, _bot_exempt=True)
        )

    def _neighbour_authorized(self, message: Message) -> bool:
        """Check whether a nearby/historical message is currently authorized for context."""
        identity = getattr(self, "identity", None)
        if identity is not None and identity.is_muted(message.platform, message.user_id):
            return False
        if other_mentions(message):
            return False
        if self.bot_guard.known_bot(message):
            return self._neighbour_bot_allowed(message)
        candidate = (
            message.model_copy(update={"addressed": True}) if message.kind == "group" else message
        )
        return authorize(candidate, self.s)

    def _make_message_guard(self, ctx: TurnContext) -> Callable[[], Awaitable[None]]:
        async def _guard() -> None:
            await self._message_guard(ctx)

        return _guard

    async def _message_guard(self, ctx: TurnContext) -> None:
        if await self.recalled([*ctx.members, *ctx.recalled_members, *ctx.neighbour_members]):
            raise Rejected("reply_invalidated")
        if (
            not self.batch_authorized(ctx.message, ctx.members)
            or any(
                not self._neighbour_authorized(m) or self.hot.recalled(m)
                for m in ctx.neighbour_members
            )
            or not authorize(ctx.message, self.s)
            or time.time() > ctx.job["expires"]
            or any(
                self.hot.recalled(m) or any(self.hot.recalled(m, r) for r in m.reply_ids)
                for m in ctx.members
            )
        ):
            raise Rejected("reply_invalidated")
        if await session_epoch(self.sessions, ctx.message) != ctx.session["epoch"]:
            raise Rejected("reply_invalidated")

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
        if message.kind == "group":
            ctx.frozen_relevance = await self.store.runtime.filters.group_context(message, limit=24)
        elif message.kind == "private" and session.get("enabled") and history:
            ctx.frozen_relevance = [
                redact_excerpt(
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
        if previews:
            current["web_preview_untrusted"] = previews[:2]
        if not authorize(message, self.s) or self.store.runtime.is_resting_for(message):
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
        if ctx.previews:
            payload["web_preview_untrusted"] = ctx.previews[:2]
        if ctx.image_sources:
            payload["image_sources"] = ctx.image_sources
        if ctx.audio_sources:
            payload["audio_sources"] = ctx.audio_sources
        return payload

    async def _screen_and_admit_history(self, ctx: TurnContext, current: dict[str, Any]) -> bool:
        message = ctx.message
        ctx.audit_id = uuid.uuid4().hex
        ctx.job["_audit_id"] = ctx.audit_id
        try:
            ctx.module_queries = self.life_engine.query_options()
            ctx.intent = await self.ai.screen(
                current,
                ctx.job["subject"],
                purpose="message",
                group=message.kind == "group",
                message=message,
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
        if not authorize(message, self.s):
            await self.store.runtime.filters.update_audit(ctx.audit_id, "cancelled", "unauthorized")
            return False
        ctx.sandbox = getattr(ctx.intent, "sandbox_mode", False)
        if not ctx.sandbox and is_persona_owner(message, self.s) and hasattr(self, "world_state"):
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
            engage_now = self.world_state.clock() if hasattr(self, "world_state") else time.time()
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
        # Ambient group traffic only becomes a conversation once the gate opts in.
        if not ctx.direct_chat:
            await ctx.turn.enter_async_context(self.world_state.experience.chatting())
        invited_bots: set[str] = set()
        if not ctx.sandbox and len(ctx.members) == 1 and owner(message, self.s):
            invited_bots = await self.bot_guard.invite(message)
        if self.bot_guard.known_bot(message) and await self.bot_guard.allowed_reply_target(
            message, message.user_id
        ):
            invited_bots.add(message.user_id)
        ctx.invited_bots = invited_bots

    # ------------------------------------------------------------------
    # Phase 2: Neighbour media, historical image recall & turn files
    # ------------------------------------------------------------------

    async def _phase_load_media_and_files(self, ctx: TurnContext) -> None:
        ctx.digested_events = {
            match.group(1)
            for entry in ctx.history
            if (match := re.match(r"^\[附图摘要，消息([^：\]]+)：", str(entry.get("text", ""))))
        }
        ctx.current_events = {m.event_id for m in ctx.members}
        if ctx.message.kind == "group" and not ctx.sandbox:
            await self._load_neighbour_group_media(ctx)
        if (
            ctx.img_limit > 0
            and not ctx.sandbox
            and not ctx.images
            and PRIOR_IMAGE_REF_RE.search(ctx.message.text)
        ):
            recalled_images, recalled_sources = await recall_historical_images(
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
                ctx.filtered_nearby,
                ctx.history_events,
                ctx.current_events,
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
        while len(cache) > _BOT_NEARBY_SCREEN_CACHE_MAX:
            cache.popitem(last=False)

    async def _screen_bot_nearby_messages(self, ctx: TurnContext, message: Message) -> None:
        cache = self._bot_nearby_screen_cache()
        now_mono = time.monotonic()
        blocked_keys: set[str] = set()
        unscreened: list[tuple[Message, str]] = []
        for m in ctx.filtered_nearby:
            if not self.bot_guard.known_bot(m):
                continue
            cache_key = self._bot_nearby_screen_key(m)
            cached = cache.get(cache_key)
            if cached is not None and (now_mono - cached[1]) < _BOT_NEARBY_SCREEN_CACHE_TTL:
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
                if str(exc) not in _BOT_NEARBY_SAFETY_REJECTIONS:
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
        for m in nearby:
            if m.event_id in ctx.history_events or m.event_id in ctx.current_events:
                continue
            if not self._neighbour_authorized(m):
                continue
            if self.hot.recalled(m) or await self.recalled([m]):
                continue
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
        audio_nearby = [
            m
            for m in ctx.filtered_nearby
            if m.audios
            and not self.bot_guard.known_bot(m)
            and m.event_id not in consumed_audio_events
            and (m.user_id == message.user_id or PRIOR_AUDIO_REF_RE.search(message.text))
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

    # ------------------------------------------------------------------
    # Phase 3: Concurrent context gathering & turn capabilities
    # ------------------------------------------------------------------

    async def _phase_gather_context(self, ctx: TurnContext) -> None:
        message = ctx.message
        ctx.verified_owner_turn = is_persona_owner(message, self.s) and all(
            is_persona_owner(m, self.s) for m in ctx.members
        )
        ctx.public = not (message.kind == "private" and is_persona_owner(message, self.s))
        if not ctx.sandbox:
            related_user_ids = [
                *(m.user_id for m in ctx.members),
                *(uid for m in ctx.members for uid in m.mentioned_ids if uid != m.bot_id),
                *(m.user_id for m in ctx.filtered_nearby if not self.bot_guard.known_bot(m)),
                *(str(item.get("user_id", "")) for item in ctx.history[-8:]),
            ]
            is_known_bot = self.bot_guard.known_bot(message)
            now_ts = time.time()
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
        self._compute_allowed_at(ctx)

    def _apply_affection_context(
        self,
        ctx: TurnContext,
        ctx_results: dict[str, Any],
        aff_member_order: list[str],
    ) -> None:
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
                sender_aff_payload["silent_poke_hint"] = _build_silent_poke_hint(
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
                    entry["silent_poke_hint"] = _build_silent_poke_hint(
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
        ctx.explicit_voice = explicit_voice_request(*(m.text for m in ctx.members), message.text)
        explicit_song = self._is_explicit_song_request(*(m.text for m in ctx.members), message.text)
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
            and bool(self.songs.titles)
            and self.voice_reply.allowed_for_song(message, sandbox=ctx.sandbox)
            and cooldown_ok
        )
        if ctx.allow_voice:
            ctx.payload["voice_reply_available"] = True
        if ctx.allow_sing_song:
            ctx.payload["song_catalog"] = self.songs.catalog_entries()
            ctx.payload["song_full_supported"] = platform_supports_full_song(message)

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
        allowed_at = valid_at_targets(
            message, context_members, self.s, invited_bots=ctx.invited_bots
        )
        if ctx.sandbox:
            allowed_at = set()
        ctx.allowed_at = allowed_at
        if allowed_at:
            ctx.payload["allowed_at_qqs"] = sorted(allowed_at)

    # ------------------------------------------------------------------
    # Phase 4: Bilibili video hook OR main generation & web-search loop
    # ------------------------------------------------------------------

    async def _phase_generate_turn(self, ctx: TurnContext) -> _TurnGenerationOutcome:
        bvid = await self._resolve_turn_bvid(ctx)
        if bvid:
            result = await self._run_bili_video_turn(ctx, bvid)
            return _TurnGenerationOutcome(result=result)
        return await self._run_chat_generation(ctx)

    async def _resolve_turn_bvid(self, ctx: TurnContext) -> str | None:
        message = ctx.message
        is_watch_cmd = bool(re.search(r"(?:^|\s)/watch-video(?:\s|$)", ctx.direct))
        allow_video = (
            not ctx.sandbox
            and not self.modules.inactive_reason("bilibili_surf")
            and not self.bot_guard.known_bot(message)
            and can_watch_video(message, ctx.members)
            and (
                not ctx.aff_active
                or (ctx.caps.allow_video_watch if is_watch_cmd else ctx.caps.allow_bili_summary)
            )
        )
        if not allow_video:
            return None
        bvid = message.video_ids[0] if message.video_ids else extract_bvid(message.text)
        if not bvid and message.short_urls:
            bvid = await self.bili.resolve_short(message.short_urls[0])
        return bvid

    async def _execute_web_search(
        self, ctx: TurnContext, clean_query: str, *, trigger: str
    ) -> None:
        message = ctx.message
        controller = self.store.runtime.web_search
        self.store.groups.phase(message, "generating")
        active_batch = self.store.groups.active.get(self.store.session_scope(message))
        ctx.payload["web_search_status"] = "unavailable"
        search_trace: dict[str, Any] = {}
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
                if _callable_supports_kwarg(self.ai.search, "search_trace"):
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
                    web_search=_build_web_search_audit("grounded", trigger, search_trace),
                )
            else:
                if not controller.config.enabled:
                    ctx.payload["web_search_status"] = "disabled"
                self.record("web_search_empty")
                await self.store.runtime.filters.record_generation(
                    ctx.audit_id,
                    diagnostics=search_trace.get("provider_diagnostics"),
                    web_search=_build_web_search_audit(
                        ctx.payload["web_search_status"],
                        trigger,
                        search_trace,
                        reason="web_search_empty",
                    ),
                )
        except Rejected as exc:
            if str(exc) in _SEARCH_RETHROW_ERRORS:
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
                web_search=_build_web_search_audit(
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
        try:
            read_kwargs: dict[str, Any] = {
                "context_hint": context_hint,
                "before_call": ctx.guard,
                "cancel_event": active_batch.cancel if active_batch else None,
            }
            if _callable_supports_kwarg(self.ai.read_urls, "read_trace"):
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
                    web_search=_build_web_search_audit("grounded", "url_context", read_trace),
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
                    web_search=_build_web_search_audit(
                        "disabled" if not controller.config.enabled else "unavailable",
                        "url_context",
                        read_trace,
                        reason="url_context_empty",
                    ),
                )
        except Rejected as exc:
            if str(exc) in _SEARCH_RETHROW_ERRORS:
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
                web_search=_build_web_search_audit(
                    audit_status,
                    "url_context",
                    read_trace,
                    reason=code,
                ),
            )
        await self._message_guard(ctx)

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
        allow_watch = bool(
            getattr(self, "video_watch", None) is not None
            and getattr(self, "bili", None) is not None
            and hasattr(watcher, "public_material")
            and "bili_watch_status" not in ctx.payload
            and not ctx.direct_video_watched
            and can_watch_video(message, ctx.members)
            and (not ctx.aff_active or ctx.caps.allow_bili_summary)
        )
        return True, allow_owner_browse, allow_watch

    async def _execute_bili_watch(self, ctx: TurnContext, lookup: BiliLookup) -> None:
        message = ctx.message
        self.store.groups.phase(message, "generating")
        ctx.payload["bili_watch_status"] = "unavailable"
        parsed_ref = parse_bili_watch_query(lookup.query)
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
            deadline = message.created_at + 900
            if deadline > float(ctx.job.get("expires", 0) or 0):
                ctx.job["expires"] = deadline
                async with self.store.transaction():
                    await self.store.db.execute(
                        "UPDATE jobs SET expires=? WHERE id=? AND status='working'",
                        (deadline, ctx.job["id"]),
                    )
        try:
            try:
                video_meta = await bili.video(bvid)
            except Rejected as exc:
                if str(exc) in _SEARCH_RETHROW_ERRORS or str(exc) in {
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
            if _callable_supports_kwarg(pm_fn, "guard"):
                pm_kwargs["guard"] = ctx.guard
            if _callable_supports_kwarg(pm_fn, "page"):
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
            with model_work("bili.chat_watch", message.event_id or ctx.job["id"]):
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
            secrets = configured_secrets(self.s)
            raw_title = (
                (material.get("title") if isinstance(material, dict) else None)
                or getattr(video_meta, "title", "")
                or ""
            )
            clean_title = ""
            if isinstance(raw_title, str) and raw_title.strip():
                try:
                    clean_title = safe_output(
                        " ".join(clean_text(raw_title).split()).strip(),
                        secrets,
                        limit=120,
                    )
                except Rejected:
                    clean_title = ""
            filtered_summary = filter_reply_links(str(raw_summary or ""), public=ctx.public)
            cleaned_summary = clean_text(filtered_summary).strip()
            clean_summary = (
                safe_output(cleaned_summary, secrets, limit=1500) if cleaned_summary else ""
            )
            if not clean_summary:
                ctx.payload["bili_watch_status"] = "empty"
                await self._message_guard(ctx)
                return
            clean_mode = (
                safe_output(" ".join(clean_text(watch_mode).split()).strip(), secrets, limit=48)
                if watch_mode.strip()
                else "text"
            )
            clean_scope = (
                safe_output(" ".join(clean_text(watch_scope).split()).strip(), secrets, limit=48)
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
            if watch_reason:
                cleaned_note = " ".join(clean_text(str(watch_reason)).split()).strip()
                if cleaned_note:
                    try:
                        findings["note"] = safe_output(cleaned_note, secrets, limit=64)
                    except Rejected:
                        pass
            ctx.payload["bili_watch_findings"] = findings
            ctx.payload["bili_watch_status"] = "done"
        except Rejected as exc:
            if str(exc) in _SEARCH_RETHROW_ERRORS:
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
        if mode in BILI_LOOKUP_OWNER_MODES and not ctx.bili_lookup_owner_browse:
            ctx.payload["bili_lookup_status"] = "owner_private_only"
            return
        query = (lookup.query or "").strip()
        label = ""
        try:
            if mode == "search_video":
                res = await watcher.search(query, search_type="video", limit=6)
            elif mode == "search_user":
                res = await watcher.search(query, search_type="bili_user", limit=6)
            elif mode == "trending":
                rid = resolve_ranking_rid(query) if query else None
                label = (
                    f"{RANKING_RID_NAMES.get(rid, str(rid))}分区排行"
                    if rid is not None
                    else "综合热门"
                )
                res = await watcher.trending(rid=rid, limit=8)
            else:
                res = await watcher.browse(mode, media_id=query, limit=8)
            raw_items = (
                res.get("items")
                if isinstance(res, dict) and isinstance(res.get("items"), list)
                else []
            )
            secrets = configured_secrets(self.s)
            cap = 6 if mode in {"search_video", "search_user"} else 8
            sanitized_items = _sanitize_bili_lookup_items(raw_items, secrets=secrets, limit=cap)
            if not sanitized_items:
                ctx.payload["bili_lookup_status"] = "empty"
                await self._message_guard(ctx)
                return
            with model_work("bili.chat_lookup", message.event_id or ctx.job["id"]):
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
            if str(exc) in _SEARCH_RETHROW_ERRORS:
                raise
            ctx.payload["bili_lookup_status"] = str(exc) or "unavailable"
            self.record("bili_lookup_failed")
        await self._message_guard(ctx)

    async def _prepare_lookup_and_search(self, ctx: TurnContext) -> bool:
        message = ctx.message
        allow_lookup = not ctx.sandbox and not self.bot_guard.known_bot(message)
        raw_turn_text = ctx.members[-1].command_text or ctx.members[-1].text
        explicit_web = explicit_search(raw_turn_text)
        natural_web_cue = natural_search_cue(raw_turn_text)
        controller = self.store.runtime.web_search
        defer_to_model_search = False
        can_bili_lookup, can_bili_owner, can_bili_watch = self._bili_lookup_capability(
            ctx, allow_lookup=allow_lookup
        )
        bili_cue = can_bili_lookup and not explicit_web and _has_bilibili_lookup_cue(raw_turn_text)
        ctx.bili_lookup_available = False
        ctx.bili_lookup_owner_browse = False
        ctx.bili_watch_available = False
        ctx.web_search_model_available = False

        query_name = getattr(ctx.intent, "module_query", None)
        turn_urls = extract_readable_urls([*ctx.members, message], settings=self.s, limit=2)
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
                and not has_concrete_search_subject(raw_turn_text)
            ):
                defer_to_model_search = True
            else:
                try:
                    query = search_query(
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
        if can_bili_lookup and not bili_cue and "module_query_result" not in ctx.payload:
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
        if tier >= 3 and not ctx.sandbox and platform_supports_quick_ack(self, message):
            self.background(self.quick_ack(ctx.job, message, ctx.guard))
        if not ctx.sandbox and platform_supports_typing(self, message):
            await send_platform_typing(self, message)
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
        actions, folded = parse_actions(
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
        first_actions, first_folded = self._parse_chat_actions(
            ctx, generated, tier=tier, allow_search_req=True
        )
        if first_actions.bili_lookup is None and not first_actions.search_query:
            raw_bili_mode, had_raw_lookup = _extract_raw_lookup_request(generated)
            if not (had_raw_lookup and not _actions_have_deliverable_content(first_actions)):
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
            try:
                clean_model_query = sanitize_model_search_query(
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
            raw_bili_mode, had_raw_lookup = _extract_raw_lookup_request(generated)
            if not (had_raw_lookup and not _actions_have_deliverable_content(second_actions)):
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
        gen_scenario = (
            Scenario.OWNER_PRIVATE
            if message.kind == "private" and is_persona_owner(message, self.s)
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
        parsed = parse_reply(generated, message, self.s, allowed_at_qqs=ctx.allowed_at)
        result = self.output(parsed.text) if parsed.text else ""
        return _TurnGenerationOutcome(result=result, parsed=parsed, meme_tag=parsed.meme_tag)

    # ------------------------------------------------------------------
    # Phase 5: Post-generation persistence, action finalization & queuing
    # ------------------------------------------------------------------

    async def _phase_finalize_turn(self, ctx: TurnContext, outcome: _TurnGenerationOutcome) -> None:
        if outcome.actions is not None:
            await self._finalize_chat_actions_turn(
                ctx, actions=outcome.actions, folded=outcome.folded
            )
            return
        message = ctx.message
        if await session_epoch(self.sessions, message) != ctx.session["epoch"]:
            await self.store.runtime.filters.update_audit(
                ctx.audit_id, "cancelled", "epoch_changed"
            )
            return
        parsed = outcome.parsed
        result = outcome.result
        meme_tag = outcome.meme_tag
        if parsed is None:
            parsed = parse_reply(result, message, self.s, allowed_at_qqs=ctx.allowed_at)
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
        await self.store.enqueue_reply(
            ctx.job["id"],
            message,
            self.output(result) if result else "",
            session_epoch=ctx.session["epoch"],
            meme_tag=meme_tag,
            meme_eligible=ctx.public and platform_supports_sticker(self, message),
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
        if (
            ctx.sandbox
            or not platform_supports_emoji_like(self, message)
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
        now_ts = time.time()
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

    async def _run_bili_video_turn(self, ctx: TurnContext, bvid: str) -> str:
        ctx.direct_video_watched = True
        message = ctx.message
        deadline = message.created_at + (
            900 if self.video_watch.config.enabled else self.s.event_ttl_seconds
        )
        if self.video_watch.config.enabled:
            async with self.store.transaction():
                await self.store.db.execute(
                    "UPDATE jobs SET expires=? WHERE id=? AND status='working'",
                    (deadline, ctx.job["id"]),
                )

        async def video_guard():
            if self.modules.inactive_reason("bilibili_surf"):
                raise Rejected("module_disabled")
            if not self.batch_authorized(message, ctx.members) or time.time() >= deadline:
                raise Rejected("video_watch_invalidated")
            if await session_epoch(self.sessions, message) != ctx.session["epoch"]:
                raise Rejected("video_watch_invalidated")

        await video_guard()
        page = _extract_bvid_page(message.text, bvid)
        if page == 1 and ctx.members:
            for member in ctx.members:
                member_page = _extract_bvid_page(member.text, bvid)
                if member_page > 1:
                    page = member_page
                    break
        video = await self.bili.video(bvid)
        pm_fn = self.bili_watcher.public_material
        pm_kwargs: dict[str, Any] = {"guard": video_guard}
        if _callable_supports_kwarg(pm_fn, "page"):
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
            text = filter_reply_links(analysis.text, public=ctx.public)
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
            text = filter_reply_links(summary_text, public=ctx.public)
        # Sources and generated summaries are deliberately excluded from conversation memory.
        return self.output(text)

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
                folded = None
        return farewell_bypass, farewell_bypass_user_ids, folded

    async def _run_post_action_side_effects(self, ctx: TurnContext, actions: Any) -> None:
        message = ctx.message
        if (
            platform_supports_sticker(self, message)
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
        if actions.trigger_action and ctx.verified_owner_turn:
            self._spawn_owner_chat_action(
                actions.trigger_action,
                context_message=message,
                context_members=list(ctx.members),
            )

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
        if not ctx.sandbox and (
            (actions.emoji_like and platform_supports_emoji_like(self, message))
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
            check_memory_text(actions.image_digest, self.s)
        if actions.audio_gist:
            try:
                check_memory_text(actions.audio_gist, self.s)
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
            recap_message = ctx.message.model_copy(
                update={
                    "text": apply_audio_memory_tags(
                        ctx.message.text, msg_durs, gist=actions.audio_gist
                    )
                }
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
            self._record_actions_owner_recap(ctx, actions, folded)
        await self.store.runtime.filters.update_audit(ctx.audit_id, "queued")

    def _record_owner_turn_recap(self, message: Message, reply_text: str) -> None:
        memory_hub = getattr(self, "memory_hub", None)
        if memory_hub is not None and hasattr(memory_hub, "record_turn_recap"):
            memory_hub.record_turn_recap(message, reply_text)
