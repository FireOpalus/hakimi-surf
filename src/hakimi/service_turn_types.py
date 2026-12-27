"""Shared data models, constants, and pure helpers for inbound chat turns."""

from __future__ import annotations

import dataclasses
import functools
import json
import re
import sys
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

from hakimi_plugin_sdk.bili_common import URL_RE, extract_url_video_ref

from .models import Message
from .security import Rejected, clean_text, safe_output
from .vector_codec import supports_kwarg
from .web_search import SearchRequest

_FACADE_MODULE = f"{__package__}.service_turn" if __package__ else "hakimi.service_turn"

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
_BILI_EXPLICIT_ID_RE = re.compile(
    r"(?:\bBV[1-9A-HJ-NP-Za-km-z]{10}\b|\bav\d{4,}\b|bilibili\.com|b23\.tv)",
    re.IGNORECASE,
)
_BILI_FEATURE_CUE_RE = re.compile(
    r"(?:[uU][pP]主|阿婆主|稍后再看|收藏夹|关注动态|关注列表|直播间|谁开播|开播了吗?|"
    r"热门榜|分区榜|排行榜|全站必看|入站必刷|弹幕|三连|投币|番剧)"
)
_BILI_VIDEO_CUE_RE = re.compile(
    r"(?:(?:看|点开|帮我看|查|搜|找|翻|刷).{0,12}(?:视频|正片|那期|这期|切片|攻略|评测|榜单|热门)|"
    r"(?:视频|正片|那期|这期).{0,10}(?:讲了啥|讲什么|说啥|说什么|内容|字幕|弹幕|热评|第?\d+[pP]))"
)
_BILI_HISTORY_FOLLOWUP_RE = re.compile(
    r"(?:点开|看看|看下|看一眼|讲了啥|讲什么|说啥|说什么|第?\d+[pP]|第一个|第二个|那条|这条|那期|这期|字幕)"
)


def _resolve_facade(name: str, fallback: Any) -> Any:
    """Resolve `name` through `hakimi.service_turn` when loaded (preserves monkeypatches)."""
    mod = sys.modules.get(_FACADE_MODULE)
    if mod is not None:
        return getattr(mod, name, fallback)
    return fallback


def _has_bilibili_lookup_cue(text: str) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    brand_re = _resolve_facade("_BILI_BRAND_RE", _BILI_BRAND_RE)
    verb_re = _resolve_facade("_BILI_LOOKUP_VERB_RE", _BILI_LOOKUP_VERB_RE)
    return bool(brand_re.search(text) and verb_re.search(text))


def _has_bilibili_natural_cue(
    text: str,
    *,
    history: list[dict[str, Any]] | None = None,
) -> bool:
    """Return True when the turn mentions Bilibili/video lookup or follows up a recent BV."""
    if not isinstance(text, str) or not text.strip():
        return False
    brand_re = _resolve_facade("_BILI_BRAND_RE", _BILI_BRAND_RE)
    if (
        _has_bilibili_lookup_cue(text)
        or brand_re.search(text)
        or _BILI_EXPLICIT_ID_RE.search(text)
        or _BILI_FEATURE_CUE_RE.search(text)
        or _BILI_VIDEO_CUE_RE.search(text)
    ):
        return True
    if history and _BILI_HISTORY_FOLLOWUP_RE.search(text):
        for item in history[-6:]:
            if isinstance(item, dict) and _BILI_EXPLICIT_ID_RE.search(str(item.get("text", ""))):
                return True
    return False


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
        or getattr(actions, "doodle_spec", None)
        or (actions.sticker is not None and actions.sticker.label)
        or actions.emoji_like
        or actions.poke_qq
    )


def _sanitize_bili_lookup_items(
    raw_items: list[Any], *, secrets: list[str], limit: int
) -> list[dict[str, Any]]:
    clean_text_fn = _resolve_facade("clean_text", clean_text)
    safe_output_fn = _resolve_facade("safe_output", safe_output)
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
                trimmed = " ".join(clean_text_fn(val).split()).strip()
                if not trimmed:
                    continue
                cap = 160 if key in {"desc", "description", "text"} else 80
                try:
                    clean_item[key] = safe_output_fn(trimmed, secrets, limit=cap)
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
    url_re = _resolve_facade("URL_RE", URL_RE)
    extract_ref_fn = _resolve_facade("extract_url_video_ref", extract_url_video_ref)
    for raw in url_re.findall(text):
        ref = extract_ref_fn(raw.rstrip("。，）)"))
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
    doodle_requested: bool = False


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
    file_nearby: list[Message] = dataclasses.field(default_factory=list)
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
    allow_doodle: bool = False
    doodle_requested: bool = False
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

    @functools.cached_property
    def search_request(self) -> SearchRequest:
        return SearchRequest.from_members(self.members or [self.message])


@dataclasses.dataclass
class _TurnGenerationOutcome:
    """Structured output of Phase 4 generation (Bilibili summary, JSON actions, or plain reply)."""

    actions: Any = None
    folded: str | None = None
    result: str = ""
    parsed: Any = None
    meme_tag: str | None = None
