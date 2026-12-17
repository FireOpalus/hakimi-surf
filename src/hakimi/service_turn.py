"""Inbound chat turn pipeline facade and `_ServiceTurnMixin` composition for `Service`."""

from __future__ import annotations

import asyncio
import time as time
from contextlib import AsyncExitStack

from hakimi_plugin_sdk.bili_common import (
    RANKING_RID_NAMES as RANKING_RID_NAMES,
)
from hakimi_plugin_sdk.bili_common import (
    URL_RE as URL_RE,
)
from hakimi_plugin_sdk.bili_common import (
    extract_bvid as extract_bvid,
)
from hakimi_plugin_sdk.bili_common import (
    extract_url_video_ref as extract_url_video_ref,
)
from hakimi_plugin_sdk.bili_common import (
    resolve_ranking_rid as resolve_ranking_rid,
)

from .affection import LEGACY_AFFECTION_PLATFORMS as LEGACY_AFFECTION_PLATFORMS
from .affection_rules import (
    capabilities_for_score as capabilities_for_score,
)
from .affection_rules import (
    is_inbound_poke_message as is_inbound_poke_message,
)
from .affection_rules import (
    is_substantive_speech as is_substantive_speech,
)
from .attention import can_watch_video as can_watch_video
from .audio_media import is_direct_audio as is_direct_audio
from .bot_server import is_persona_owner as is_persona_owner
from .commands import SingCommandReply as SingCommandReply
from .doodle import natural_doodle_cue as natural_doodle_cue
from .gateway import redact_excerpt as redact_excerpt
from .generation_policy import Scenario as Scenario
from .group_pipeline import other_mentions as other_mentions
from .group_pipeline import record_line as record_line
from .media_turn import (
    PRIOR_AUDIO_REF_RE as PRIOR_AUDIO_REF_RE,
)
from .media_turn import (
    PRIOR_IMAGE_REF_RE as PRIOR_IMAGE_REF_RE,
)
from .media_turn import (
    recall_historical_images as recall_historical_images,
)
from .memory_compressor import check_memory_text as check_memory_text
from .mentions import parse_reply as parse_reply
from .mentions import valid_at_targets as valid_at_targets
from .models import Message
from .models import Video as Video
from .outbound_actions import (
    BILI_LOOKUP_OWNER_MODES as BILI_LOOKUP_OWNER_MODES,
)
from .outbound_actions import (
    BiliLookup as BiliLookup,
)
from .outbound_actions import (
    parse_actions as parse_actions,
)
from .outbound_actions import (
    parse_bili_watch_query as parse_bili_watch_query,
)
from .outgoing import (
    platform_supports_emoji_like as platform_supports_emoji_like,
)
from .outgoing import (
    platform_supports_full_song as platform_supports_full_song,
)
from .outgoing import (
    platform_supports_quick_ack as platform_supports_quick_ack,
)
from .outgoing import (
    platform_supports_sticker as platform_supports_sticker,
)
from .outgoing import (
    platform_supports_typing as platform_supports_typing,
)
from .outgoing import (
    send_platform_typing as send_platform_typing,
)
from .output_links import filter_reply_links as filter_reply_links
from .routing import RouteDecision as RouteDecision
from .security import (
    Rejected,
)
from .security import (
    authorize as authorize,
)
from .security import (
    clean_text as clean_text,
)
from .security import (
    configured_secrets as configured_secrets,
)
from .security import (
    owner as owner,
)
from .security import (
    safe_output as safe_output,
)
from .service_turn_admit import _ServiceTurnAdmitMixin
from .service_turn_bili import _ServiceTurnBiliMixin
from .service_turn_context import _ServiceTurnContextMixin
from .service_turn_finalize import _ServiceTurnFinalizeMixin
from .service_turn_generate import _ServiceTurnGenerateMixin
from .service_turn_lookup import _ServiceTurnLookupMixin
from .service_turn_media import _ServiceTurnMediaMixin
from .service_turn_screen import _ServiceTurnScreenMixin
from .service_turn_types import (
    _BILI_BRAND_RE as _BILI_BRAND_RE,
)
from .service_turn_types import (
    _BILI_LOOKUP_VERB_RE as _BILI_LOOKUP_VERB_RE,
)
from .service_turn_types import (
    _BOT_NEARBY_SAFETY_REJECTIONS as _BOT_NEARBY_SAFETY_REJECTIONS,
)
from .service_turn_types import (
    _BOT_NEARBY_SCREEN_CACHE_MAX as _BOT_NEARBY_SCREEN_CACHE_MAX,
)
from .service_turn_types import (
    _BOT_NEARBY_SCREEN_CACHE_TTL as _BOT_NEARBY_SCREEN_CACHE_TTL,
)
from .service_turn_types import (
    _SEARCH_RETHROW_ERRORS as _SEARCH_RETHROW_ERRORS,
)
from .service_turn_types import (
    TurnContext as TurnContext,
)
from .service_turn_types import (
    _actions_have_deliverable_content as _actions_have_deliverable_content,
)
from .service_turn_types import (
    _build_silent_poke_hint as _build_silent_poke_hint,
)
from .service_turn_types import (
    _build_web_search_audit as _build_web_search_audit,
)
from .service_turn_types import (
    _callable_supports_kwarg as _callable_supports_kwarg,
)
from .service_turn_types import (
    _extract_bvid_page as _extract_bvid_page,
)
from .service_turn_types import (
    _extract_raw_lookup_request as _extract_raw_lookup_request,
)
from .service_turn_types import (
    _has_bilibili_lookup_cue as _has_bilibili_lookup_cue,
)
from .service_turn_types import (
    _has_bilibili_natural_cue as _has_bilibili_natural_cue,
)
from .service_turn_types import (
    _PreGateOutcome as _PreGateOutcome,
)
from .service_turn_types import (
    _sanitize_bili_lookup_items as _sanitize_bili_lookup_items,
)
from .service_turn_types import (
    _supports_kwarg_cached as _supports_kwarg_cached,
)
from .service_turn_types import (
    _TurnGenerationOutcome as _TurnGenerationOutcome,
)
from .session_manager import apply_audio_memory_tags as apply_audio_memory_tags
from .session_manager import session_epoch as session_epoch
from .social import owner_target_scope as owner_target_scope
from .streaming import cancellable as cancellable
from .url_context import extract_readable_urls as extract_readable_urls
from .vector_codec import supports_kwarg as supports_kwarg
from .voice_reply import explicit_voice_request as explicit_voice_request
from .web_search import (
    explicit_search as explicit_search,
)
from .web_search import (
    has_concrete_search_subject as has_concrete_search_subject,
)
from .web_search import (
    natural_search_cue as natural_search_cue,
)
from .web_search import (
    sanitize_model_search_query as sanitize_model_search_query,
)
from .web_search import (
    search_query as search_query,
)
from .work_usage import model_work as model_work

__all__ = [
    "TurnContext",
    "_PreGateOutcome",
    "_ServiceTurnMixin",
    "_TurnGenerationOutcome",
    "_actions_have_deliverable_content",
    "_build_silent_poke_hint",
    "_build_web_search_audit",
    "_callable_supports_kwarg",
    "_extract_bvid_page",
    "_extract_raw_lookup_request",
    "_has_bilibili_lookup_cue",
    "_sanitize_bili_lookup_items",
    "_supports_kwarg_cached",
]


class _ServiceTurnMixin(
    _ServiceTurnAdmitMixin,
    _ServiceTurnScreenMixin,
    _ServiceTurnMediaMixin,
    _ServiceTurnContextMixin,
    _ServiceTurnLookupMixin,
    _ServiceTurnBiliMixin,
    _ServiceTurnGenerateMixin,
    _ServiceTurnFinalizeMixin,
):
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
