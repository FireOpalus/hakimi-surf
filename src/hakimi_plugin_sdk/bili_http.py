"""Shared Bilibili HTTP protocol, WBI/SPI session, and response-parsing helpers.

Single source of truth imported by:
- standalone ``plugins/bilibili/{client,patrol}.py`` remote plugin container
- built-in ``hakimi.modules.platforms.bilibili/{bilibili,bili_watcher}.py`` fallback

Must remain 100% free of ``hakimi.*`` imports (stdlib + ``httpx`` + ``pydantic``
+ ``hakimi_plugin_sdk.bili_common`` only) so it works cleanly inside the
isolated ``plugins/Dockerfile`` container.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import math
import random
import re
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hakimi_plugin_sdk.bili_common import (
    ACCEPT_LANGUAGE,
    API_ORIGIN,
    API_ORIGINS,
    BVID,
    BVID_RE,
    COOKIE_NAMES,
    COVER_URL_RE,
    CREDENTIAL_KEYS,
    DANMAKU_SEG_PATH,
    GET_PATHS,
    LIVE_API_ORIGIN,
    LIVE_AUTH_GET_PATHS,
    MAX_COVER_THUMB_BYTES,
    MID_RE,
    ORIGIN_REFERERS,
    POST_PATHS,
    PUBLIC_DEGRADE_ERRORS,
    PUBLIC_READ_PATHS,
    PUBLIC_USER_AGENT,
    RANKING_RID_NAMES,
    RISK_CODES,
    SEC_CH_UA,
    SEC_CH_UA_MOBILE,
    SEC_CH_UA_PLATFORM,
    SPI_PATH,
    URL_RE,
    USER_AGENT,
    VC_API_ORIGIN,
    VC_GET_PATHS,
    VC_POST_PATHS,
    BiliPolicy,
    CredentialUpdate,
    Pick,
    Selection,
    clean_bili_text,
    extract_url_bvid,
    extract_video_ref,
    has_voucher,
    resolve_ranking_rid,
    subtitle_text,
    validate_cookie,
    validate_short_link,
    validate_subtitle_url,
    video_duration,
    wbi_keys,
    wbi_sign,
)
from hakimi_plugin_sdk.bili_danmaku import (
    MAX_SEG_BYTES,
    normalize_danmaku_highlights,
    parse_dm_seg_mobile_reply,
    summarize_danmaku,
)

# ---------------------------------------------------------------------------
# Protocol endpoints, error sets & policy presets
# ---------------------------------------------------------------------------

PUBLIC_API_PATHS: frozenset[str] = frozenset(
    {"/x/web-interface/view", "/x/polymer/web-dynamic/v1/feed/space"}
)
LIVE_API_PATHS: frozenset[str] = frozenset({"/room/v1/Room/get_info"})
PUBLIC_DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": PUBLIC_USER_AGENT,
    "Accept-Language": ACCEPT_LANGUAGE,
    "Sec-Ch-Ua": SEC_CH_UA,
    "Sec-Ch-Ua-Mobile": SEC_CH_UA_MOBILE,
    "Sec-Ch-Ua-Platform": SEC_CH_UA_PLATFORM,
    "Referer": "https://www.bilibili.com/",
}
CIRCUIT_BREAK_SECONDS = 900.0
PUBLIC_CACHE_MAX_SIZE = 128
REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})

NODE_TRANSPORT_ERRORS: frozenset[str] = frozenset(
    {"node_disconnected", "node_not_dispatched", "node_rpc_timeout", "node_unavailable"}
)
PLUGIN_NODE_TRANSPORT_ERRORS: frozenset[str] = NODE_TRANSPORT_ERRORS | frozenset(
    {"plugin_disconnected", "plugin_rpc_timeout"}
)
POST_FALLBACK_TRANSPORT_ERRORS: frozenset[str] = frozenset(
    {"node_disconnected", "node_not_dispatched"}
)
PLUGIN_POST_FALLBACK_TRANSPORT_ERRORS: frozenset[str] = POST_FALLBACK_TRANSPORT_ERRORS | frozenset(
    {"plugin_disconnected"}
)

RISK_API_CODES: frozenset[int] = frozenset({-101, -352, -412})
PUBLIC_RISK_API_CODES: frozenset[int] = frozenset({-352, -412})
DEFAULT_RISK_HTTP_STATUSES: frozenset[int] = frozenset({401, 403, 412, 429})
CDN_DECOUPLED_RISK_HTTP_STATUSES: frozenset[int] = frozenset({412, 429})

NAV_PATH = "/x/web-interface/nav"
RCMD_FEED_PATH = "/x/web-interface/wbi/index/top/feed/rcmd"
RCMD_FEED_PARAMS: dict[str, Any] = {
    "ps": 12,
    "fresh_idx": 1,
    "fresh_type": 4,
    "feed_version": "V8",
    "homepage_ver": 1,
    "version": 1,
}
DYNAMIC_FEED_PATH = "/x/polymer/web-dynamic/v1/feed/all"
DYNAMIC_FEED_PARAMS: dict[str, str] = {"type": "video", "platform": "web"}
DYNAMIC_FEED_ALL_PARAMS: dict[str, str] = {"type": "all", "platform": "web"}
VIEW_PATH = "/x/web-interface/view"
PLAYER_WBI_PATH = "/x/player/wbi/v2"
REPLY_PATH = "/x/v2/reply"
REPLY_SUB_PATH = "/x/v2/reply/reply"
RELATION_PATH = "/x/web-interface/archive/relation"
LIKE_PATH = "/x/web-interface/archive/like"
FAV_FOLDERS_PATH = "/x/v3/fav/folder/created/list-all"
FAV_DEAL_PATH = "/x/v3/fav/resource/deal"
FAV_RESOURCE_LIST_PATH = "/x/v3/fav/resource/list"
SPACE_FEED_PATH = "/x/polymer/web-dynamic/v1/feed/space"
LIVE_ROOM_INFO_PATH = "/room/v1/Room/get_info"
SEARCH_TYPE_PATH = "/x/web-interface/wbi/search/type"
POPULAR_PATH = "/x/web-interface/popular"
RANKING_PATH = "/x/web-interface/ranking/v2"
TOVIEW_PATH = "/x/v2/history/toview"
HISTORY_CURSOR_PATH = "/x/web-interface/history/cursor"
COIN_TODAY_EXP_PATH = "/x/web-interface/coin/today/exp"
COIN_ADD_PATH = "/x/web-interface/coin/add"
USER_RELATION_PATH = "/x/relation"
RELATION_MODIFY_PATH = "/x/relation/modify"
MSGFEED_REPLY_PATH = "/x/msgfeed/reply"
MSGFEED_AT_PATH = "/x/msgfeed/at"
MSGFEED_LIKE_PATH = "/x/msgfeed/like"
LIVE_FOLLOWING_PATH = "/xlive/web-ucenter/user/following"
VC_FETCH_MSGS_PATH = "/svr_sync/v1/svr_sync/fetch_session_msgs"
VC_SEND_MSG_PATH = "/web_im/v1/web_im/send_msg"

_HTML_EM_RE = re.compile(r"</?em\b[^>]*>", re.IGNORECASE)
_BROWSE_KINDS: frozenset[str] = frozenset(
    {"toview", "favorites", "history", "live_following", "rich_dynamics"}
)

ACCOUNT_UNAVAILABLE_ERRORS: frozenset[str] = frozenset(
    {"bili_account_unavailable", "bili_account_upstream_error"}
)
SUBTITLE_UNAVAILABLE_ERRORS: frozenset[str] = ACCOUNT_UNAVAILABLE_ERRORS | frozenset(
    {"upstream_body_too_large"}
)
SILENT_PATROL_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "gemini_unavailable",
        "gemini_circuit_open",
        "budget_hard_stop",
        "budget_exhausted",
        "budget_circuit_open",
    }
)


@dataclass(frozen=True)
class BiliAccountPolicy:
    """Behavioral policy differences between remote plugin and built-in watcher."""

    transport_errors: frozenset[str]
    post_fallback_errors: frozenset[str]
    risk_http_statuses: frozenset[int]
    auth_401_expired_on_cookie: bool = False
    ignore_subtitle_http_risk: bool = False
    skip_subtitle_envelope_risk: bool = False
    catch_all_delegated_exceptions: bool = False
    always_sleep_on_pace: bool = False
    include_cid_and_cover_in_material: bool = True
    validate_bvid_in_public_material: bool = True


PLUGIN_ACCOUNT_POLICY = BiliAccountPolicy(
    transport_errors=PLUGIN_NODE_TRANSPORT_ERRORS,
    post_fallback_errors=PLUGIN_POST_FALLBACK_TRANSPORT_ERRORS,
    risk_http_statuses=CDN_DECOUPLED_RISK_HTTP_STATUSES,
    auth_401_expired_on_cookie=True,
    ignore_subtitle_http_risk=True,
    skip_subtitle_envelope_risk=True,
    catch_all_delegated_exceptions=True,
    always_sleep_on_pace=False,
    include_cid_and_cover_in_material=True,
    validate_bvid_in_public_material=True,
)
BUILTIN_ACCOUNT_POLICY = BiliAccountPolicy(
    transport_errors=NODE_TRANSPORT_ERRORS,
    post_fallback_errors=POST_FALLBACK_TRANSPORT_ERRORS,
    risk_http_statuses=DEFAULT_RISK_HTTP_STATUSES,
    auth_401_expired_on_cookie=False,
    ignore_subtitle_http_risk=False,
    skip_subtitle_envelope_risk=False,
    catch_all_delegated_exceptions=False,
    always_sleep_on_pace=True,
    include_cid_and_cover_in_material=False,
    validate_bvid_in_public_material=False,
)


# ---------------------------------------------------------------------------
# Public metadata models & pure parsers
# ---------------------------------------------------------------------------


class PublicVideo(BaseModel):
    """Validated public Bilibili video metadata payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    bvid: str = Field(pattern=rf"^{BVID}$")
    mid: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    title: str = Field(max_length=200)
    description: str = Field(max_length=2000)
    author: str = Field(max_length=100)
    published_at: int = 0
    duration: int | None = None
    views: int | None = None
    likes: int | None = None
    tags: list[str] = Field(default_factory=list)


def optional_non_negative_int(value: Any) -> int | None:
    """Parse a finite non-negative integer/float (excluding booleans), or return None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return int(value)
    return None


def extract_video_tags(data: dict[str, Any]) -> list[str]:
    """Extract up to 10 normalized short tag names from a public video payload."""
    raw_tags = data.get("tags")
    tags: list[str] = []
    if isinstance(raw_tags, list):
        for item in raw_tags[:10]:
            label = (
                clean_bili_text(str(item.get("tag_name", "")))
                if isinstance(item, dict)
                else clean_bili_text(str(item))
            )
            if label and label not in tags:
                tags.append(label[:32])
    elif isinstance(data.get("tname"), str):
        tname = clean_bili_text(data["tname"])[:32]
        if tname:
            tags.append(tname)
    return tags


def parse_public_video_fields(
    bvid: str,
    data: dict[str, Any],
    *,
    error_cls: Callable[[str], Exception] = ValueError,
    require_pubdate: bool = False,
    strict_str_fields: bool = False,
) -> dict[str, Any]:
    """Validate and normalize public ``/x/web-interface/view`` fields."""
    try:
        if data["bvid"] != bvid:
            raise ValueError("bvid_mismatch")
        owner = data["owner"]
        raw_title, raw_desc, raw_author = data["title"], data.get("desc", ""), owner["name"]
        if strict_str_fields and not all(
            isinstance(v, str) for v in (raw_title, raw_desc, raw_author)
        ):
            raise TypeError("non_string_field")
        raw_pub = data["pubdate"] if require_pubdate else data.get("pubdate", 0)
        if isinstance(raw_pub, bool):
            raise ValueError("invalid_pubdate")
        stat = data.get("stat") if isinstance(data.get("stat"), dict) else {}
        return {
            "bvid": bvid,
            "mid": str(owner["mid"]),
            "title": clean_bili_text(raw_title if strict_str_fields else str(raw_title))[:200],
            "description": clean_bili_text(raw_desc if strict_str_fields else str(raw_desc))[:2000],
            "author": clean_bili_text(raw_author if strict_str_fields else str(raw_author))[:100],
            "published_at": int(raw_pub),
            "duration": optional_non_negative_int(data.get("duration")),
            "views": optional_non_negative_int(stat.get("view", data.get("views"))),
            "likes": optional_non_negative_int(stat.get("like", data.get("likes"))),
            "tags": extract_video_tags(data),
        }
    except (KeyError, TypeError, ValueError):
        raise error_cls("bilibili_schema_changed") from None


def parse_public_video(
    bvid: str,
    data: dict[str, Any],
    *,
    error_cls: Callable[[str], Exception] = ValueError,
) -> dict[str, Any]:
    """Parse ``/x/web-interface/view`` data into a validated :class:`PublicVideo` dict."""
    fields = parse_public_video_fields(bvid, data, error_cls=error_cls)
    try:
        return PublicVideo(**fields).model_dump()
    except (TypeError, ValueError, ValidationError):
        raise error_cls("bilibili_schema_changed") from None


def parse_space_updates_raw(
    mid: str,
    data: dict[str, Any],
    *,
    error_cls: Callable[[str], Exception] = ValueError,
    strict_str_fields: bool = False,
) -> list[dict[str, Any]]:
    """Parse ``/x/polymer/web-dynamic/v1/feed/space`` items into normalized dicts."""
    items = data.get("items")
    if not isinstance(items, list):
        raise error_cls("bilibili_schema_changed")
    by_bvid: dict[str, dict[str, Any]] = {}
    try:
        for item in items[:50]:
            if not isinstance(item, dict) or item.get("type") != "DYNAMIC_TYPE_AV":
                continue
            modules = item["modules"]
            author = modules["module_author"]
            major = modules["module_dynamic"]["major"]
            if str(author["mid"]) != mid or major.get("type") != "MAJOR_TYPE_ARCHIVE":
                continue
            archive = major["archive"]
            pub_ts = author["pub_ts"]
            if isinstance(pub_ts, bool):
                raise ValueError("invalid_pub_ts")
            raw_title, raw_desc, raw_author = (
                archive["title"],
                archive.get("desc", ""),
                author["name"],
            )
            if strict_str_fields and not all(
                isinstance(v, str) for v in (raw_title, raw_desc, raw_author)
            ):
                raise TypeError("non_string_field")
            bvid = archive["bvid"]
            by_bvid[bvid] = {
                "bvid": bvid,
                "mid": mid,
                "title": clean_bili_text(raw_title if strict_str_fields else str(raw_title))[:200],
                "description": clean_bili_text(raw_desc if strict_str_fields else str(raw_desc))[
                    :2000
                ],
                "author": clean_bili_text(raw_author if strict_str_fields else str(raw_author))[
                    :100
                ],
                "published_at": int(pub_ts),
                "duration": optional_non_negative_int(
                    archive.get("duration", archive.get("duration_text"))
                ),
            }
    except (KeyError, TypeError, ValueError):
        raise error_cls("bilibili_schema_changed") from None
    return sorted(by_bvid.values(), key=lambda v: v["published_at"], reverse=True)


def parse_space_updates(
    mid: str,
    data: dict[str, Any],
    *,
    error_cls: Callable[[str], Exception] = ValueError,
) -> list[dict[str, Any]]:
    """Parse space dynamic uploads into validated :class:`PublicVideo` dicts."""
    raw_items = parse_space_updates_raw(mid, data, error_cls=error_cls)
    try:
        return [PublicVideo(**row).model_dump() for row in raw_items]
    except (TypeError, ValueError, ValidationError):
        raise error_cls("bilibili_schema_changed") from None


def parse_live_info(
    room_id: str,
    data: dict[str, Any],
    *,
    error_cls: Callable[[str], Exception] = ValueError,
) -> dict[str, Any]:
    """Validate and normalize ``/room/v1/Room/get_info`` payload."""
    status = data.get("live_status")
    if isinstance(status, bool) or status not in {0, 1, 2}:
        raise error_cls("invalid_live_status")
    return {
        "room_id": room_id,
        "live_status": status,
        "title": clean_bili_text(str(data.get("title", "")))[:120],
        "area": clean_bili_text(str(data.get("area_name", "")))[:40],
    }


def validate_public_envelope(
    result: Any, *, logger: logging.Logger | None = None
) -> tuple[dict[str, Any] | None, bool]:
    """Validate public API JSON envelope; returns ``(data_dict_or_none, risk_412)``."""
    code = result.get("code") if isinstance(result, dict) else None
    is_int_code = isinstance(code, int) and not isinstance(code, bool)
    if not is_int_code or code != 0 or not isinstance(result.get("data"), dict):
        risk_412 = is_int_code and code in PUBLIC_RISK_API_CODES
        if risk_412 and logger is not None:
            logger.warning("event=bilibili_http_412")
        return None, risk_412
    return result["data"], False


def _log_public_http_status(status_or_detail: int | str, logger: logging.Logger | None) -> bool:
    text = str(status_or_detail)
    if re.search(r"(?<!\d)412(?!\d)", text):
        if logger is not None:
            logger.warning("event=bilibili_http_412")
        return True
    if re.search(r"(?<!\d)403(?!\d)", text):
        if logger is not None:
            logger.warning("event=bilibili_http_403")
    elif re.search(r"(?<!\d)429(?!\d)", text):
        if logger is not None:
            logger.warning("event=bilibili_http_429")
    return False


# ---------------------------------------------------------------------------
# Account / patrol headers, cookies, risk classifiers & pure parsers
# ---------------------------------------------------------------------------


def format_cookie_header(creds: dict[str, str], *, subtitle: bool = False) -> str:
    """Format cookie dictionary into a Cookie header value (empty for subtitles)."""
    if subtitle:
        return ""
    return "; ".join(
        COOKIE_NAMES[key] + "=" + value
        for key, value in creds.items()
        if value and key in COOKIE_NAMES
    )


def build_public_headers(
    *, live: bool = False, user_agent: str = PUBLIC_USER_AGENT
) -> dict[str, str]:
    """Build Chrome 136 browser-like headers for anonymous public Bilibili GET requests."""
    referer = ORIGIN_REFERERS["live"][0] if live else ORIGIN_REFERERS["api"][0]
    return {
        "User-Agent": user_agent,
        "Accept-Language": ACCEPT_LANGUAGE,
        "Sec-Ch-Ua": SEC_CH_UA,
        "Sec-Ch-Ua-Mobile": SEC_CH_UA_MOBILE,
        "Sec-Ch-Ua-Platform": SEC_CH_UA_PLATFORM,
        "Referer": referer,
    }


def build_bili_headers(
    creds: dict[str, str],
    *,
    subtitle: bool = False,
    origin: str = "api",
    user_agent: str = USER_AGENT,
) -> dict[str, str]:
    """Build Chrome 136 origin-aware Bilibili API or cookie-free subtitle-CDN headers."""
    referer, origin_hdr = ORIGIN_REFERERS.get(origin, ORIGIN_REFERERS["api"])
    headers: dict[str, str] = {
        "User-Agent": user_agent,
        "Accept-Language": ACCEPT_LANGUAGE,
        "Sec-Ch-Ua": SEC_CH_UA,
        "Sec-Ch-Ua-Mobile": SEC_CH_UA_MOBILE,
        "Sec-Ch-Ua-Platform": SEC_CH_UA_PLATFORM,
        "Referer": "https://www.bilibili.com/" if subtitle else referer,
    }
    if not subtitle:
        headers["Origin"] = origin_hdr
        cookie = format_cookie_header(creds, subtitle=False)
        if cookie:
            headers["Cookie"] = cookie
    return headers


def select_request_cookies(
    creds: dict[str, str], *, subtitle: bool = False, public: bool = False
) -> dict[str, str]:
    """Select non-empty cookies allowed for a delegated Bilibili request."""
    if subtitle or (public and not creds.get("sessdata")):
        return {}
    return {k: v for k, v in creds.items() if v and k in COOKIE_NAMES}


def merge_credentials(current: dict[str, str], update: CredentialUpdate) -> dict[str, str]:
    """Apply a :class:`CredentialUpdate` onto the current credential mapping."""
    if update.clear:
        return {key: "" for key in CREDENTIAL_KEYS}
    return {key: getattr(update, key) or current[key] for key in CREDENTIAL_KEYS}


def strip_legacy_policy_fields(raw_policy: dict[str, Any]) -> dict[str, Any]:
    """Drop deprecated standalone patrol schedule keys before BiliPolicy validation."""
    return {k: v for k, v in raw_policy.items() if k not in {"times", "jitter_minutes"}}


def mask_account_mid(account: dict[str, Any] | None) -> str | None:
    """Return masked trailing-4-digit MID label or None."""
    if not isinstance(account, dict) or not account.get("mid"):
        return None
    return "…" + str(account["mid"])[-4:]


def normalize_cover_url(raw_pic: Any) -> str | None:
    """Normalize a Bilibili cover URL from ``http://`` or ``//`` to ``https://`` and validate it."""
    if not isinstance(raw_pic, str):
        return None
    candidate = raw_pic.strip()
    if not candidate:
        return None
    if candidate.startswith("//"):
        candidate = "https:" + candidate
    elif candidate[:7].lower() == "http://":
        candidate = "https://" + candidate[7:]
    if ".." in candidate or not COVER_URL_RE.fullmatch(candidate):
        return None
    return candidate


def validate_cover_thumbnail_url(cover_url: Any) -> bool:
    """Strict allowlist check for cover thumbnail URLs (HTTPS only, no traversal)."""
    return (
        isinstance(cover_url, str)
        and ".." not in cover_url
        and bool(COVER_URL_RE.fullmatch(cover_url))
    )


def validate_cover_thumbnail_response(res: Any) -> dict[str, Any] | None:
    """Validate a bounded JPEG cover thumbnail RPC response payload."""
    if not isinstance(res, dict) or res.get("mime_type") != "image/jpeg":
        return None
    n_bytes, data_b64 = res.get("bytes"), res.get("data_b64")
    if (
        isinstance(n_bytes, bool)
        or not isinstance(n_bytes, int)
        or not (1 <= n_bytes <= MAX_COVER_THUMB_BYTES)
        or not isinstance(data_b64, str)
        or not data_b64
    ):
        return None
    try:
        raw = base64.b64decode(data_b64, validate=True)
    except ValueError:
        return None
    return dict(res) if 1 <= len(raw) <= MAX_COVER_THUMB_BYTES else None


def validate_bili_request_target(
    path: str,
    *,
    post: dict[str, Any] | None = None,
    subtitle: bool = False,
    public: bool = False,
    origin: str = "api",
    error_cls: Callable[[str], Exception] = ValueError,
) -> None:
    """Enforce read-only public allowlist, subtitle CDN allowlist, and multi-origin allowlists."""
    if origin not in API_ORIGINS:
        raise error_cls("bili_endpoint_forbidden")
    if public and (
        post is not None or origin != "api" or (not subtitle and path not in PUBLIC_READ_PATHS)
    ):
        raise error_cls("bili_public_read_only")
    if subtitle:
        if post is not None or origin != "api":
            raise error_cls("bili_subtitle_host_forbidden")
        validate_subtitle_url(path, error_cls=error_cls)
        return
    if origin == "api":
        if path not in (POST_PATHS if post is not None else GET_PATHS):
            raise error_cls("bili_endpoint_forbidden")
        if post is not None and path == RELATION_MODIFY_PATH:
            if str(post.get("act", "")) not in {"1", "2"}:
                raise error_cls("bili_endpoint_forbidden")
        elif post is not None and path == COIN_ADD_PATH:
            if str(post.get("multiply", "")) not in {"1", "2"} or str(
                post.get("select_like", "0")
            ) not in {"0", "1"}:
                raise error_cls("bili_endpoint_forbidden")
    elif origin == "live":
        if post is not None or path not in LIVE_AUTH_GET_PATHS:
            raise error_cls("bili_endpoint_forbidden")
    elif origin == "vc":
        if path not in (VC_POST_PATHS if post is not None else VC_GET_PATHS):
            raise error_cls("bili_endpoint_forbidden")


def classify_http_status_risk(
    status_code: int,
    *,
    policy: BiliAccountPolicy,
    subtitle: bool = False,
    has_session_cookie: bool = False,
) -> str | None:
    """Map an HTTP status code to a risk cooldown reason, or None if non-risk."""
    if subtitle and policy.ignore_subtitle_http_risk:
        return None
    if status_code in policy.risk_http_statuses:
        return "bili_account_risk"
    if policy.auth_401_expired_on_cookie and has_session_cookie and status_code == 401:
        return "bili_cookie_expired"
    return None


def classify_delegated_http_status_risk(
    code: str,
    detail: str,
    *,
    policy: BiliAccountPolicy,
    subtitle: bool = False,
    has_session_cookie: bool = False,
) -> str | None:
    """Map a delegated ``bili_http_status`` RPC error detail to a risk reason or None."""
    if subtitle and policy.ignore_subtitle_http_risk:
        return None
    if policy.auth_401_expired_on_cookie:
        combined = f"{code}:{detail}"
        pattern = "|".join(str(s) for s in sorted(policy.risk_http_statuses))
        if pattern and re.search(rf"(?<!\d)({pattern})(?!\d)", combined):
            return "bili_account_risk"
        if has_session_cookie and re.search(r"(?<!\d)401(?!\d)", combined):
            return "bili_cookie_expired"
        return None
    return "bili_account_risk" if detail in {str(s) for s in policy.risk_http_statuses} else None


def is_anonymous_nav_wbi_response(
    obj: dict[str, Any],
    *,
    public: bool,
    has_session_cookie: bool,
    subtitle: bool,
    is_post: bool,
    path: str,
) -> bool:
    """Return True when logged-out ``/x/web-interface/nav`` validly exposes public WBI keys."""
    if not (
        public
        and not has_session_cookie
        and not subtitle
        and not is_post
        and path == NAV_PATH
        and obj.get("code") == -101
        and isinstance(obj.get("data"), dict)
        and obj["data"].get("isLogin") is False
        and not has_voucher(obj)
    ):
        return False
    try:
        wbi_keys(obj["data"])
    except (AttributeError, TypeError, ValueError):
        return False
    return True


def classify_envelope_risk(obj: dict[str, Any], *, anonymous_nav: bool = False) -> str | None:
    """Return risk reason for a Bilibili JSON envelope, or None when clean."""
    code = obj.get("code")
    is_risk_code = isinstance(code, int) and not isinstance(code, bool) and code in RISK_API_CODES
    if has_voucher(obj) or (is_risk_code and not anonymous_nav):
        return "bili_cookie_expired" if code == -101 else "bili_account_risk"
    return None


def parse_spi_buvid4_response(obj: dict[str, Any]) -> tuple[str | None, str, str]:
    """Parse ``/x/frontend/finger/spi`` response into ``(risk_reason, status, buvid4_value)``."""
    risk_reason = classify_envelope_risk(obj)
    if risk_reason is not None:
        return risk_reason, "unavailable", ""
    code, data = obj.get("code"), obj.get("data")
    if (
        isinstance(code, int)
        and not isinstance(code, bool)
        and code == 0
        and isinstance(data, dict)
    ):
        try:
            value = validate_cookie(data.get("b_4", ""))
        except ValueError:
            value = ""
        if value:
            return None, "ready", value
    return None, "unavailable", ""


def parse_coin_balance(data: dict[str, Any]) -> float | None:
    """Extract finite non-negative ``data.money`` coin balance from ``/x/web-interface/nav``."""
    if not isinstance(data, dict):
        return None
    raw = data.get("money")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or val < 0:
        return None
    return int(val) if val.is_integer() else round(val, 2)


def parse_nav_account(
    data: dict[str, Any], *, error_cls: Callable[[str], Exception] = ValueError
) -> tuple[str | None, str, tuple[str, str] | None, float | None]:
    """Validate ``/x/web-interface/nav`` -> ``(risk_reason, mid, wbi_keys, coin_balance)``."""
    if data.get("isLogin") is not True:
        return "bili_cookie_expired", "", None, None
    mid = str(data.get("mid", ""))
    if not MID_RE.fullmatch(mid):
        raise error_cls("bili_account_schema_changed")
    return None, mid, wbi_keys(data, error_cls=error_cls), parse_coin_balance(data)


def strip_html_em(text: Any) -> str:
    """Strip Bilibili search ``<em>`` highlight tags and normalize text."""
    return clean_bili_text(_HTML_EM_RE.sub("", str(text or "")))


def parse_rcmd_feed_candidates(feed: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Parse homepage recommendation feed items into deduplicated candidate dicts."""
    found: dict[str, dict[str, Any]] = {}
    for row in (feed.get("item") or [])[:10]:
        if not isinstance(row, dict) or row.get("goto") != "av":
            continue
        bv = row.get("bvid", "")
        if not isinstance(bv, str) or not BVID_RE.fullmatch(bv):
            continue
        owner = row.get("owner") if isinstance(row.get("owner"), dict) else {}
        cand: dict[str, Any] = {
            "bvid": bv,
            "title": clean_bili_text(str(row.get("title", "")))[:120],
            "up": clean_bili_text(str(owner.get("name", "")))[:50],
            "category": clean_bili_text(str(row.get("tname", "")))[:30],
            "tags": [],
        }
        raw_mid = str(owner.get("mid", ""))
        if MID_RE.fullmatch(raw_mid):
            cand["up_mid"] = raw_mid
        found[bv] = cand
    return found


def parse_dynamic_feed_candidates(dynamic: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Parse subscribed dynamic video feed items into deduplicated candidate dicts."""
    found: dict[str, dict[str, Any]] = {}
    for row in (dynamic.get("items") or [])[:12]:
        if not isinstance(row, dict) or row.get("type") != "DYNAMIC_TYPE_AV":
            continue
        modules = row.get("modules") or {}
        author = modules.get("module_author") or {}
        archive = ((modules.get("module_dynamic") or {}).get("major") or {}).get("archive") or {}
        bv = archive.get("bvid", "")
        if not isinstance(bv, str) or not BVID_RE.fullmatch(bv):
            continue
        cand: dict[str, Any] = {
            "bvid": bv,
            "title": clean_bili_text(str(archive.get("title", "")))[:120],
            "up": clean_bili_text(str(author.get("name", "")))[:50],
            "category": "关注动态",
            "tags": [],
        }
        raw_mid = str(author.get("mid", ""))
        if MID_RE.fullmatch(raw_mid):
            cand["up_mid"] = raw_mid
        found[bv] = cand
        if len(found) >= 5:
            break
    return found


def _extract_dynamic_item_compact(
    row: dict[str, Any], *, allow_forward: bool
) -> dict[str, Any] | None:
    dtype = str(row.get("type") or "")
    modules = row.get("modules") if isinstance(row.get("modules"), dict) else {}
    author = modules.get("module_author") if isinstance(modules.get("module_author"), dict) else {}
    dyn = modules.get("module_dynamic") if isinstance(modules.get("module_dynamic"), dict) else {}
    desc_obj = dyn.get("desc") if isinstance(dyn.get("desc"), dict) else {}
    major = dyn.get("major") if isinstance(dyn.get("major"), dict) else {}
    opus = major.get("opus") if isinstance(major.get("opus"), dict) else {}
    opus_summary = opus.get("summary") if isinstance(opus.get("summary"), dict) else {}

    up_name = clean_bili_text(author.get("name", ""))[:50]
    raw_mid = str(author.get("mid", ""))
    up_mid = raw_mid if MID_RE.fullmatch(raw_mid) else ""
    raw_ts = author.get("pub_ts", 0)
    pub_ts = (
        int(raw_ts)
        if isinstance(raw_ts, int) and not isinstance(raw_ts, bool) and raw_ts > 0
        else 0
    )
    text = clean_bili_text(desc_obj.get("text") or opus_summary.get("text") or "")[:300]
    id_str = clean_bili_text(row.get("id_str", ""))[:32]

    if dtype == "DYNAMIC_TYPE_AV":
        archive = major.get("archive") if isinstance(major.get("archive"), dict) else {}
        bvid = str(archive.get("bvid") or "")
        if not BVID_RE.fullmatch(bvid):
            return None
        item: dict[str, Any] = {
            "id_str": id_str,
            "type": "av",
            "up": up_name,
            "up_mid": up_mid,
            "pub_ts": pub_ts,
            "bvid": bvid,
            "title": clean_bili_text(archive.get("title", ""))[:120],
            "text": text or clean_bili_text(archive.get("desc", ""))[:200],
        }
        cover = normalize_cover_url(archive.get("cover"))
        if cover:
            item["cover_url"] = cover
        dur_text = clean_bili_text(archive.get("duration_text", ""))[:20]
        if dur_text:
            item["duration_text"] = dur_text
        return item

    if dtype == "DYNAMIC_TYPE_DRAW":
        draw_urls: list[str] = []
        draw_obj = major.get("draw") if isinstance(major.get("draw"), dict) else {}
        raw_pics = draw_obj.get("items") or opus.get("pics") or []
        if isinstance(raw_pics, list):
            for pic in raw_pics[:4]:
                if not isinstance(pic, dict):
                    continue
                url = normalize_cover_url(pic.get("src") or pic.get("url"))
                if url and url not in draw_urls:
                    draw_urls.append(url)
        item = {
            "id_str": id_str,
            "type": "draw",
            "up": up_name,
            "up_mid": up_mid,
            "pub_ts": pub_ts,
            "text": text,
            "draw_urls": draw_urls,
        }
        opus_title = clean_bili_text(opus.get("title", ""))[:120]
        if opus_title:
            item["title"] = opus_title
        return item if (text or draw_urls or opus_title) else None

    if dtype == "DYNAMIC_TYPE_WORD":
        if not text:
            return None
        return {
            "id_str": id_str,
            "type": "word",
            "up": up_name,
            "up_mid": up_mid,
            "pub_ts": pub_ts,
            "text": text,
        }

    if dtype == "DYNAMIC_TYPE_FORWARD" and allow_forward:
        item = {
            "id_str": id_str,
            "type": "forward",
            "up": up_name,
            "up_mid": up_mid,
            "pub_ts": pub_ts,
            "text": text,
        }
        orig_raw = row.get("orig")
        if isinstance(orig_raw, dict):
            orig = _extract_dynamic_item_compact(orig_raw, allow_forward=False)
            if orig is not None:
                item["orig"] = orig
        return item if (text or "orig" in item) else None

    return None


def parse_rich_dynamics(data: dict[str, Any], *, limit: int = 12) -> list[dict[str, Any]]:
    """Parse ``/x/polymer/web-dynamic/v1/feed/all`` rich dynamics (AV/DRAW/WORD/FORWARD)."""
    cap = max(1, min(int(limit), 12))
    out: list[dict[str, Any]] = []
    for row in (data.get("items") or [])[:20]:
        if not isinstance(row, dict):
            continue
        parsed = _extract_dynamic_item_compact(row, allow_forward=True)
        if parsed is not None:
            out.append(parsed)
        if len(out) >= cap:
            break
    return out


def parse_search_results(
    data: dict[str, Any], *, search_type: str = "video", limit: int = 10
) -> list[dict[str, Any]]:
    """Parse WBI ``/x/web-interface/wbi/search/type`` results (``video`` or ``bili_user``)."""
    max_limit = 12 if search_type == "video" else 10
    cap = max(1, min(int(limit), max_limit))
    raw_list = data.get("result")
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    if search_type == "bili_user":
        for row in raw_list:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("mid", ""))
            if not MID_RE.fullmatch(mid):
                continue
            uname = strip_html_em(row.get("uname", ""))[:50]
            if not uname:
                continue
            verify = row.get("official_verify")
            verify_desc = (
                clean_bili_text(verify.get("desc", ""))[:80] if isinstance(verify, dict) else ""
            )
            out.append(
                {
                    "mid": mid,
                    "uname": uname,
                    "usign": strip_html_em(row.get("usign", ""))[:150],
                    "fans": optional_non_negative_int(row.get("fans")) or 0,
                    "videos": optional_non_negative_int(row.get("videos")) or 0,
                    "level": optional_non_negative_int(row.get("level")) or 0,
                    "verify_desc": verify_desc,
                }
            )
            if len(out) >= cap:
                break
        return out

    for row in raw_list:
        if not isinstance(row, dict):
            continue
        bvid = str(row.get("bvid") or "")
        if not BVID_RE.fullmatch(bvid):
            continue
        item: dict[str, Any] = {
            "bvid": bvid,
            "title": strip_html_em(row.get("title", ""))[:120],
            "author": clean_bili_text(row.get("author", ""))[:50],
            "mid": str(row.get("mid", "")) if MID_RE.fullmatch(str(row.get("mid", ""))) else "",
            "description": strip_html_em(row.get("description", ""))[:200],
            "duration": clean_bili_text(row.get("duration", ""))[:20],
            "views": optional_non_negative_int(row.get("play")),
            "danmaku": optional_non_negative_int(row.get("video_review", row.get("danmaku"))),
            "pubdate": optional_non_negative_int(row.get("pubdate")) or 0,
            "category": clean_bili_text(row.get("typename", ""))[:30],
        }
        cover = normalize_cover_url(row.get("pic"))
        if cover:
            item["cover_url"] = cover
        out.append(item)
        if len(out) >= cap:
            break
    return out


def parse_trending_feed(data: dict[str, Any], *, limit: int = 15) -> list[dict[str, Any]]:
    """Parse ``/x/web-interface/popular`` or ``/x/web-interface/ranking/v2`` video list."""
    cap = max(1, min(int(limit), 20))
    raw_list = data.get("list")
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        bvid = str(row.get("bvid") or "")
        if not BVID_RE.fullmatch(bvid):
            continue
        owner = row.get("owner") if isinstance(row.get("owner"), dict) else {}
        stat = row.get("stat") if isinstance(row.get("stat"), dict) else {}
        rcmd = row.get("rcmd_reason") if isinstance(row.get("rcmd_reason"), dict) else {}
        raw_mid = str(owner.get("mid", ""))
        item: dict[str, Any] = {
            "bvid": bvid,
            "title": clean_bili_text(row.get("title", ""))[:120],
            "up": clean_bili_text(owner.get("name", ""))[:50],
            "up_mid": raw_mid if MID_RE.fullmatch(raw_mid) else "",
            "category": clean_bili_text(row.get("tname", ""))[:30],
            "duration": optional_non_negative_int(row.get("duration")),
            "views": optional_non_negative_int(stat.get("view")),
            "likes": optional_non_negative_int(stat.get("like")),
            "desc": clean_bili_text(row.get("desc", ""))[:160],
        }
        reason_txt = clean_bili_text(rcmd.get("content", ""))[:80]
        if reason_txt:
            item["rcmd_reason"] = reason_txt
        cover = normalize_cover_url(row.get("pic"))
        if cover:
            item["cover_url"] = cover
        out.append(item)
        if len(out) >= cap:
            break
    return out


def parse_toview_list(data: dict[str, Any], *, limit: int = 20) -> list[dict[str, Any]]:
    """Parse ``/x/v2/history/toview`` Watch Later items."""
    cap = max(1, min(int(limit), 20))
    raw_list = data.get("list")
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        bvid = str(row.get("bvid") or "")
        if not BVID_RE.fullmatch(bvid):
            continue
        owner = row.get("owner") if isinstance(row.get("owner"), dict) else {}
        raw_mid = str(owner.get("mid", ""))
        out.append(
            {
                "bvid": bvid,
                "title": clean_bili_text(row.get("title", ""))[:120],
                "up": clean_bili_text(owner.get("name", ""))[:50],
                "up_mid": raw_mid if MID_RE.fullmatch(raw_mid) else "",
                "duration": optional_non_negative_int(row.get("duration")),
                "progress": optional_non_negative_int(row.get("progress")) or 0,
                "add_at": optional_non_negative_int(row.get("add_at")) or 0,
            }
        )
        if len(out) >= cap:
            break
    return out


def parse_fav_folders(data: dict[str, Any], *, limit: int = 20) -> list[dict[str, Any]]:
    """Parse ``/x/v3/fav/folder/created/list-all`` folder list."""
    cap = max(1, min(int(limit), 20))
    raw_list = data.get("list")
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        fid = str(row.get("id", ""))
        if not MID_RE.fullmatch(fid):
            continue
        out.append(
            {
                "id": fid,
                "title": clean_bili_text(row.get("title", ""))[:80],
                "media_count": optional_non_negative_int(row.get("media_count")) or 0,
            }
        )
        if len(out) >= cap:
            break
    return out


def parse_fav_items(data: dict[str, Any], *, limit: int = 15) -> list[dict[str, Any]]:
    """Parse ``/x/v3/fav/resource/list`` favorite folder media items."""
    cap = max(1, min(int(limit), 15))
    raw_list = data.get("medias")
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        bvid = str(row.get("bvid") or row.get("bv_id") or "")
        if not BVID_RE.fullmatch(bvid):
            continue
        upper = row.get("upper") if isinstance(row.get("upper"), dict) else {}
        raw_mid = str(upper.get("mid", ""))
        out.append(
            {
                "bvid": bvid,
                "title": clean_bili_text(row.get("title", ""))[:120],
                "up": clean_bili_text(upper.get("name", ""))[:50],
                "up_mid": raw_mid if MID_RE.fullmatch(raw_mid) else "",
                "duration": optional_non_negative_int(row.get("duration")),
                "fav_time": optional_non_negative_int(row.get("fav_time")) or 0,
                "intro": clean_bili_text(row.get("intro", ""))[:160],
            }
        )
        if len(out) >= cap:
            break
    return out


def parse_watch_history(data: dict[str, Any], *, limit: int = 15) -> list[dict[str, Any]]:
    """Parse ``/x/web-interface/history/cursor`` watched history items."""
    cap = max(1, min(int(limit), 15))
    raw_list = data.get("list")
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        hist = row.get("history") if isinstance(row.get("history"), dict) else {}
        bvid = str(hist.get("bvid") or row.get("bvid") or "")
        if not BVID_RE.fullmatch(bvid):
            continue
        raw_mid = str(row.get("author_mid", ""))
        out.append(
            {
                "bvid": bvid,
                "title": clean_bili_text(row.get("title", ""))[:120],
                "up": clean_bili_text(row.get("author_name", ""))[:50],
                "up_mid": raw_mid if MID_RE.fullmatch(raw_mid) else "",
                "view_at": optional_non_negative_int(row.get("view_at")) or 0,
                "progress": optional_non_negative_int(row.get("progress")) or 0,
                "duration": optional_non_negative_int(row.get("duration")),
                "category": clean_bili_text(row.get("tag_name", ""))[:30],
            }
        )
        if len(out) >= cap:
            break
    return out


def parse_live_following(data: dict[str, Any], *, limit: int = 15) -> list[dict[str, Any]]:
    """Parse ``/xlive/web-ucenter/user/following`` followed live rooms."""
    cap = max(1, min(int(limit), 15))
    raw_list = data.get("list")
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        room_id = str(row.get("roomid") or row.get("room_id") or "")
        if not MID_RE.fullmatch(room_id):
            continue
        raw_uid = str(row.get("uid", ""))
        raw_status = row.get("live_status", 0)
        live_status = (
            raw_status
            if isinstance(raw_status, int)
            and not isinstance(raw_status, bool)
            and raw_status in {0, 1, 2}
            else 0
        )
        out.append(
            {
                "room_id": room_id,
                "uid": raw_uid if MID_RE.fullmatch(raw_uid) else "",
                "uname": clean_bili_text(row.get("uname", ""))[:50],
                "title": clean_bili_text(row.get("title", ""))[:120],
                "area": clean_bili_text(row.get("area_name_v2") or row.get("area_name") or "")[:40],
                "live_status": live_status,
            }
        )
        if len(out) >= cap:
            break
    return out


def parse_owner_dm_messages(
    data: dict[str, Any], *, owner_bili_uid: str, min_seqno: int = 0
) -> tuple[int, list[dict[str, Any]]]:
    """Parse ``fetch_session_msgs`` strictly filtering ``sender_uid == owner_bili_uid``.

    Returns ``(max_seqno, extracted_video_items)`` ordered oldest-first by ``seqno``.
    """
    uid = str(owner_bili_uid or "").strip()
    if not MID_RE.fullmatch(uid):
        return min_seqno, []
    messages = data.get("messages")
    if not isinstance(messages, list):
        return min_seqno, []

    max_seqno = max(0, int(min_seqno))
    extracted: list[dict[str, Any]] = []

    for msg in messages[:50]:
        if not isinstance(msg, dict):
            continue
        raw_seq = msg.get("msg_seqno")
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq <= 0:
            continue
        if raw_seq > max_seqno:
            max_seqno = raw_seq
        if raw_seq <= min_seqno:
            continue
        if str(msg.get("sender_uid", "")).strip() != uid:
            continue

        msg_type = msg.get("msg_type")
        if isinstance(msg_type, bool) or not isinstance(msg_type, int):
            continue
        raw_content = msg.get("content")
        content_obj: dict[str, Any] = {}
        if isinstance(raw_content, dict):
            content_obj = raw_content
        elif isinstance(raw_content, str) and raw_content.strip():
            try:
                loaded = json.loads(raw_content)
                if isinstance(loaded, dict):
                    content_obj = loaded
                else:
                    content_obj = {"content": raw_content}
            except ValueError:
                content_obj = {"content": raw_content}

        bvid: str | None = None
        page = 1
        short_url: str | None = None
        title = clean_bili_text(content_obj.get("title", ""))[:120]
        text = clean_bili_text(content_obj.get("content", ""))[:200]

        direct_bvid = str(content_obj.get("bvid") or "").strip()
        if BVID_RE.fullmatch(direct_bvid):
            bvid = direct_bvid

        if bvid is None:
            for field in ("url", "jump_url", "content", "title"):
                raw_val = content_obj.get(field)
                if not isinstance(raw_val, str) or not raw_val:
                    continue
                ref = extract_video_ref(raw_val)
                if ref is not None:
                    bvid, page = ref
                    break
                if short_url is None:
                    for candidate_url in URL_RE.findall(raw_val):
                        if validate_short_link(candidate_url) is not None:
                            short_url = candidate_url
                            break

        if bvid is None and short_url is None:
            continue
        extracted.append(
            {
                "seqno": raw_seq,
                "sender_uid": uid,
                "msg_type": msg_type,
                "bvid": bvid,
                "page": page,
                "short_url": short_url,
                "title": title,
                "text": text,
                "timestamp": optional_non_negative_int(msg.get("timestamp")) or 0,
            }
        )

    extracted.sort(key=lambda item: item["seqno"])
    return max_seqno, extracted


def parse_inbox_notifications(
    kind: str, data: dict[str, Any], *, since_ts: float = 0.0, limit: int = 10
) -> tuple[float, list[dict[str, Any]]]:
    """Parse ``/x/msgfeed/{reply,at,like}`` notifications newer than ``since_ts``."""
    cap = max(1, min(int(limit), 10))
    raw_items: list[Any] = []
    if kind == "like":
        latest = data.get("latest") if isinstance(data.get("latest"), dict) else {}
        total = data.get("total") if isinstance(data.get("total"), dict) else {}
        if isinstance(latest.get("items"), list):
            raw_items.extend(latest["items"])
        if isinstance(total.get("items"), list):
            raw_items.extend(total["items"])
        if not raw_items and isinstance(data.get("items"), list):
            raw_items.extend(data["items"])
    elif isinstance(data.get("items"), list):
        raw_items.extend(data["items"])

    ts_field = {"reply": "reply_time", "at": "at_time", "like": "like_time"}.get(kind, "time")
    max_ts = float(since_ts)
    parsed: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for row in raw_items[:30]:
        if not isinstance(row, dict):
            continue
        raw_ts = row.get(
            ts_field, row.get("reply_time", row.get("at_time", row.get("like_time", 0)))
        )
        ts = float(optional_non_negative_int(raw_ts) or 0)
        if ts > max_ts:
            max_ts = ts
        if ts <= since_ts:
            continue
        row_id = str(row.get("id", f"{kind}:{ts}:{len(parsed)}"))
        if row_id in seen_ids:
            continue
        seen_ids.add(row_id)

        user_obj = row.get("user") if isinstance(row.get("user"), dict) else {}
        if not user_obj and isinstance(row.get("users"), list) and row["users"]:
            first_u = row["users"][0]
            if isinstance(first_u, dict):
                user_obj = first_u
        item_obj = row.get("item") if isinstance(row.get("item"), dict) else {}
        user_name = clean_bili_text(user_obj.get("nickname", ""))[:40]
        title = clean_bili_text(item_obj.get("title", ""))[:80]
        excerpt = clean_bili_text(
            item_obj.get("source_content") or item_obj.get("target_reply_content") or ""
        )[:120]
        uri = str(item_obj.get("uri") or "")
        bvid = extract_url_bvid(uri) if uri else None
        entry: dict[str, Any] = {
            "kind": kind,
            "user": user_name,
            "title": title,
            "excerpt": excerpt,
            "ts": int(ts),
        }
        if bvid:
            entry["bvid"] = bvid
        if kind == "like":
            cnt = optional_non_negative_int(row.get("counts"))
            if cnt is not None:
                entry["counts"] = cnt
        parsed.append(entry)
        if len(parsed) >= cap:
            break

    return max_ts, parsed


def parse_view_info(
    bvid: str, info: dict[str, Any], *, error_cls: Callable[[str], Exception] = ValueError
) -> tuple[int, int, float | None, str | None]:
    """Validate ``/x/web-interface/view`` payload and return ``(aid, cid, duration, cover_url)``."""
    if info.get("bvid") != bvid:
        raise error_cls("bili_video_mismatch")
    aid, cid = info.get("aid"), info.get("cid")
    if any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in (aid, cid)):
        raise error_cls("bili_video_schema_changed")
    assert isinstance(aid, int) and isinstance(cid, int)
    return aid, cid, video_duration(info.get("duration")), normalize_cover_url(info.get("pic"))


def extract_view_pages_and_cid(
    info: dict[str, Any], default_cid: int, *, page: int = 1
) -> tuple[int, float | None, dict[str, Any] | None]:
    """Resolve requested ``page`` cid/duration and bounded ``page_info`` from view payload."""
    requested_page = (
        max(1, min(int(page), 999))
        if isinstance(page, int) and not isinstance(page, bool) and page >= 1
        else 1
    )
    pages = info.get("pages")
    if not isinstance(pages, list) or not pages:
        return default_cid, video_duration(info.get("duration")), None

    selected: dict[str, Any] | None = None
    for idx, row in enumerate(pages):
        if not isinstance(row, dict):
            continue
        p_num = row.get("page")
        if isinstance(p_num, int) and not isinstance(p_num, bool) and p_num == requested_page:
            selected = row
            break
        if idx + 1 == requested_page and selected is None:
            selected = row
    if selected is None and isinstance(pages[0], dict):
        selected = pages[0]

    resolved_cid = default_cid
    resolved_duration = video_duration(info.get("duration"))
    current_page = requested_page
    part_title = ""
    if isinstance(selected, dict):
        raw_cid = selected.get("cid")
        if isinstance(raw_cid, int) and not isinstance(raw_cid, bool) and raw_cid > 0:
            resolved_cid = raw_cid
        p_dur = video_duration(selected.get("duration"))
        if p_dur is not None:
            resolved_duration = p_dur
        raw_p = selected.get("page")
        if isinstance(raw_p, int) and not isinstance(raw_p, bool) and raw_p >= 1:
            current_page = raw_p
        part_title = clean_bili_text(selected.get("part", ""))[:80]

    parts_preview: list[dict[str, Any]] = []
    for idx, row in enumerate(pages[:10]):
        if not isinstance(row, dict):
            continue
        p_num = row.get("page")
        page_idx = (
            p_num
            if isinstance(p_num, int) and not isinstance(p_num, bool) and p_num >= 1
            else idx + 1
        )
        parts_preview.append(
            {
                "page": page_idx,
                "part": clean_bili_text(row.get("part", ""))[:60],
            }
        )
    page_info: dict[str, Any] = {
        "current_page": current_page,
        "total_pages": len(pages),
        "part_title": part_title,
        "parts": parts_preview,
    }
    return resolved_cid, resolved_duration, page_info


def extract_season_info(info: dict[str, Any]) -> dict[str, Any] | None:
    """Extract bounded ``ugc_season`` collection metadata from ``/x/web-interface/view``."""
    season = info.get("ugc_season")
    if not isinstance(season, dict):
        return None
    title = clean_bili_text(season.get("title", ""))[:100]
    intro = clean_bili_text(season.get("intro", ""))[:200]
    ep_count = optional_non_negative_int(season.get("ep_count"))
    episodes: list[dict[str, str]] = []
    sections = season.get("sections")
    if isinstance(sections, list):
        for sec in sections[:3]:
            if not isinstance(sec, dict):
                continue
            for ep in (sec.get("episodes") or [])[:10]:
                if not isinstance(ep, dict):
                    continue
                ep_bv = str(ep.get("bvid") or "")
                ep_title = clean_bili_text(ep.get("title", ""))[:80]
                if ep_title or BVID_RE.fullmatch(ep_bv):
                    entry: dict[str, str] = {"title": ep_title}
                    if BVID_RE.fullmatch(ep_bv):
                        entry["bvid"] = ep_bv
                    episodes.append(entry)
                if len(episodes) >= 10:
                    break
            if len(episodes) >= 10:
                break
    if not title and not episodes:
        return None
    out: dict[str, Any] = {"title": title}
    if ep_count is not None:
        out["ep_count"] = ep_count
    if intro:
        out["intro"] = intro
    if episodes:
        out["episodes"] = episodes
    return out


def extract_view_owner(info: dict[str, Any]) -> tuple[str, str]:
    """Extract validated ``(up_mid, up_name)`` from ``/x/web-interface/view``."""
    owner = info.get("owner")
    if not isinstance(owner, dict):
        return "", ""
    raw_mid = str(owner.get("mid", ""))
    up_mid = raw_mid if MID_RE.fullmatch(raw_mid) else ""
    up_name = clean_bili_text(owner.get("name", ""))[:50]
    return up_mid, up_name


def select_subtitle_url(
    subtitles: list[Any], *, error_cls: Callable[[str], Exception] = ValueError
) -> str | None:
    """Pick preferred Chinese subtitle track (or first track) and validate its CDN URL."""
    if not subtitles:
        return None
    sub = next(
        (
            s
            for s in subtitles
            if isinstance(s, dict) and str(s.get("lan", "")).startswith(("zh", "ai-zh"))
        ),
        subtitles[0],
    )
    url = str(sub.get("subtitle_url", "")) if isinstance(sub, dict) else ""
    url = "https:" + url if url.startswith("//") else url
    return validate_subtitle_url(url, error_cls=error_cls)


def parse_hot_comments(replies: dict[str, Any], *, max_comments: int = 5) -> list[str]:
    """Extract deduplicated pinned-top + hot comments from ``/x/v2/reply`` data."""
    raw_replies: list[Any] = []
    top_reply = (replies.get("upper") or {}).get("top")
    if isinstance(top_reply, dict):
        raw_replies.append(top_reply)
    raw_replies.extend((replies.get("hots") or replies.get("replies") or [])[:max_comments])
    comments: list[str] = []
    seen_comments: set[str] = set()
    for r in raw_replies:
        if not isinstance(r, dict):
            continue
        msg = clean_bili_text(str((r.get("content") or {}).get("message", "")))[:250].strip()
        if msg and msg not in seen_comments:
            seen_comments.add(msg)
            comments.append(msg)
        if len(comments) >= max_comments:
            break
    return comments


def parse_sub_reply_items(raw_subs: Any, *, max_subs: int = 3) -> list[str]:
    """Extract up to ``max_subs`` cleaned sub-reply text snippets."""
    if not isinstance(raw_subs, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_subs[: max_subs * 2]:
        if not isinstance(item, dict):
            continue
        msg = clean_bili_text(str((item.get("content") or {}).get("message", "")))[:180].strip()
        if msg and msg not in seen:
            seen.add(msg)
            out.append(msg)
        if len(out) >= max_subs:
            break
    return out


def parse_inline_sub_replies(
    replies: dict[str, Any], *, max_roots: int = 5, max_subs: int = 3
) -> tuple[list[dict[str, Any]], list[tuple[int, str]]]:
    """Extract inline sub-replies and identify up to 2 root rpids needing ``/x/v2/reply/reply``.

    Returns ``(inline_threads, missing_roots)`` where ``missing_roots`` contains
    ``(rpid, root_message)`` entries that have ``rcount > 0`` and no inline replies.
    """
    raw_roots: list[Any] = []
    top_reply = (replies.get("upper") or {}).get("top")
    if isinstance(top_reply, dict):
        raw_roots.append(top_reply)
    raw_roots.extend((replies.get("hots") or replies.get("replies") or [])[:max_roots])

    threads: list[dict[str, Any]] = []
    missing_roots: list[tuple[int, str]] = []
    seen_rpids: set[int] = set()

    for r in raw_roots:
        if not isinstance(r, dict):
            continue
        root_msg = clean_bili_text(str((r.get("content") or {}).get("message", "")))[:120].strip()
        if not root_msg:
            continue
        raw_rpid = r.get("rpid")
        rpid = (
            raw_rpid
            if isinstance(raw_rpid, int) and not isinstance(raw_rpid, bool) and raw_rpid > 0
            else 0
        )
        if rpid and rpid in seen_rpids:
            continue
        if rpid:
            seen_rpids.add(rpid)
        subs = parse_sub_reply_items(r.get("replies"), max_subs=max_subs)
        if subs:
            threads.append({"root": root_msg, "replies": subs})
        else:
            rcount = optional_non_negative_int(r.get("rcount")) or 0
            if rpid > 0 and rcount > 0 and len(missing_roots) < 2:
                missing_roots.append((rpid, root_msg))
        if len(threads) >= max_roots:
            break

    return threads, missing_roots


def public_patrol_candidate(data: dict[str, Any]) -> dict[str, Any]:
    """Project the same small allowlist at both ends of the patrol RPC."""

    def text(value: Any, limit: int) -> str:
        return clean_bili_text(value)[:limit] if isinstance(value, str) else ""

    def lines(key: str, count: int, limit: int) -> list[str]:
        values = data.get(key)
        if not isinstance(values, list):
            return []
        return [s for value in values[:count] if (s := text(value, limit))]

    def number(key: str) -> int:
        value = data.get(key)
        return int(value) if type(value) in (int, float) and 0 < value < 2**40 else 0

    subtitle = text(data.get("subtitle_excerpt"), 600)
    return {
        "bvid": text(data.get("bvid"), 20),
        "title": text(data.get("title"), 120),
        "author": text(data.get("author"), 50),
        "duration_sec": number("duration_sec"),
        "desc": text(data.get("desc"), 200),
        "tags": lines("tags", 5, 20),
        "pubdate": number("pubdate"),
        "has_subtitles": bool(subtitle),
        "subtitle_excerpt": subtitle,
        "hot_comments": lines("hot_comments", 3, 60),
        "danmaku": lines("danmaku", 3, 60),
    }


def build_video_material(
    *,
    bvid: str,
    cid: int,
    info: dict[str, Any],
    duration: float | None,
    transcript: str,
    complete: bool,
    subtitle_status: str,
    comments: list[str],
    cover_url: str | None = None,
    include_cid_and_cover: bool = True,
    page_info: dict[str, Any] | None = None,
    season_info: dict[str, Any] | None = None,
    up_mid: str = "",
    up_name: str = "",
    danmaku_highlights: dict[str, Any] | None = None,
    comment_sub_replies: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Construct the canonical bounded video material dictionary."""
    result: dict[str, Any] = {
        "bvid": bvid,
        "title": clean_bili_text(str(info.get("title", "")))[:150],
        "description": clean_bili_text(str(info.get("desc", "")))[:1500],
        "duration": duration,
        "subtitle_excerpt": transcript,
        "subtitle_complete": complete,
        "subtitle_status": subtitle_status,
        "hot_comments_unverified": comments,
        "material_scope": (
            "full_subtitle" if complete else "partial_subtitle" if transcript else "metadata_only"
        ),
    }
    if include_cid_and_cover:
        result["cid"] = cid
        if cover_url is not None:
            result["cover_url"] = cover_url
    if up_mid:
        result["up_mid"] = up_mid
    if up_name:
        result["up_name"] = up_name
    if page_info:
        result["page_info"] = page_info
    if season_info:
        result["season_info"] = season_info
    if danmaku_highlights:
        result["danmaku_highlights"] = danmaku_highlights
    if comment_sub_replies:
        result["comment_sub_replies"] = comment_sub_replies
    return result


def build_public_material_fallback(
    video: Any,
    *,
    error_cls: Callable[[str], Exception] = ValueError,
    validate_bvid: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Build degraded metadata-only fallback payload from a dict or Video model."""
    if isinstance(video, dict):
        bvid, title, description = (
            str(video.get("bvid") or ""),
            str(video.get("title") or ""),
            str(video.get("description") or ""),
        )
    else:
        bvid, title, description = (
            str(getattr(video, "bvid", "") or ""),
            str(getattr(video, "title", "") or ""),
            str(getattr(video, "description", "") or ""),
        )
    if validate_bvid and not BVID_RE.fullmatch(bvid):
        raise error_cls("invalid_bvid")
    return bvid, {
        "bvid": bvid,
        "title": clean_bili_text(title)[:150],
        "description": clean_bili_text(description)[:1500],
        "duration": None,
        "subtitle_excerpt": "",
        "subtitle_complete": False,
        "subtitle_status": "unavailable",
        "hot_comments_unverified": [],
        "material_scope": "metadata_only",
    }


def bound_patrol_payload(
    payload: dict[str, Any],
    *,
    max_bytes: int,
    size_fn: Callable[[dict[str, Any]], int],
    error_cls: Callable[[str], Exception] = ValueError,
) -> dict[str, Any]:
    """Bound screening/generation payload byte size while keeping subtitle claims honest."""
    if size_fn(payload) > max_bytes:
        for key in ("subtitle_excerpt", "description"):
            if key in payload and isinstance(payload[key], str):
                if key == "subtitle_excerpt" and len(payload[key]) > 500:
                    payload["subtitle_complete"] = False
                    payload["subtitle_status"] = "truncated"
                    payload["material_scope"] = "partial_subtitle"
                payload[key] = payload[key][:500]
        if "hot_comments_unverified" in payload and isinstance(
            payload["hot_comments_unverified"], list
        ):
            payload["hot_comments_unverified"] = payload["hot_comments_unverified"][:1]
        if "comment_sub_replies" in payload and isinstance(payload["comment_sub_replies"], list):
            payload["comment_sub_replies"] = payload["comment_sub_replies"][:1]
        if "danmaku_highlights" in payload and isinstance(payload["danmaku_highlights"], dict):
            dm = dict(payload["danmaku_highlights"])
            if isinstance(dm.get("top_danmaku"), list):
                dm["top_danmaku"] = dm["top_danmaku"][:5]
            if isinstance(dm.get("density_peaks"), list):
                dm["density_peaks"] = dm["density_peaks"][:2]
            payload["danmaku_highlights"] = dm
    if size_fn(payload) > max_bytes:
        for droppable in (
            "rich_dynamics",
            "danmaku_highlights",
            "comment_sub_replies",
            "season_info",
            "page_info",
            "memory_preferences",
        ):
            if droppable in payload:
                payload.pop(droppable, None)
                if size_fn(payload) <= max_bytes:
                    break
    if size_fn(payload) > max_bytes:
        raise error_cls("context_too_large")
    return payload


def parse_patrol_selection(
    raw: str,
    allowed_bvids: set[str],
    *,
    error_cls: Callable[[str], Exception] = ValueError,
) -> Selection:
    """Validate model selection JSON and enforce allowlist + deduplication."""
    selection = Selection.model_validate(json.loads(raw))
    seen: set[str] = set()
    for pick in selection.selected:
        if pick.bvid not in allowed_bvids or pick.bvid in seen:
            raise error_cls("bili_invalid_selection")
        seen.add(pick.bvid)
    return selection


def interaction_specs(aid: int, pick: Pick) -> tuple[tuple[str, bool, str, dict[str, Any]], ...]:
    """Return ordered ``(kind, requested, path, post_payload)`` specs for like/favorite."""
    return (
        ("like", pick.like, LIKE_PATH, {"aid": aid, "like": 1}),
        ("favorite", pick.favorite, FAV_DEAL_PATH, {"rid": aid, "type": 2}),
    )


def verify_favorite_folder_owned(
    folders: dict[str, Any],
    folder_id: str,
    *,
    error_cls: Callable[[str], Exception] = ValueError,
) -> None:
    """Verify the configured favorite folder ID appears in the account's created folders."""
    if not any(str(f.get("id")) == folder_id for f in (folders.get("list") or [])):
        raise error_cls("bili_favorite_folder_not_owned")


def build_watched_event_payload(
    *,
    bvid: str,
    learning_seconds: float,
    private_first: bool,
    owner_private: bool = False,
    audience: str = "",
    title: str = "",
    summary: str = "",
) -> dict[str, Any]:
    """Build sanitized ``bili_video_watched`` world event payload."""
    base: dict[str, Any] = {
        "bvid": bvid,
        "learning_seconds": max(0.0, learning_seconds),
        "activity_kind": "video_learning",
    }
    if private_first:
        base.update({"private_first": True, "owner_private": owner_private, "audience": audience})
    else:
        base.update({"title": title[:80], "summary": summary[:140]})
    return base


def format_surfed_entry(
    bvid: str, created: float, notes: str, actions: list[str], zone: ZoneInfo
) -> dict[str, Any]:
    """Format one ``recent_surfed`` context item."""
    entry: dict[str, Any] = {
        "bvid": bvid,
        "watched_at": datetime.fromtimestamp(created, zone).strftime("%m-%d %H:%M"),
        "notes": notes,
    }
    if actions:
        entry["actions"] = actions
    return entry


def format_watched_lookup(
    created: float, notes: str, actions: list[str], zone: ZoneInfo
) -> dict[str, Any]:
    """Format one ``lookup_watched`` patrol deja-vu payload."""
    return {
        "already_watched_in_patrol": True,
        "watched_at": datetime.fromtimestamp(created, zone).strftime("%Y-%m-%d %H:%M"),
        "actions_taken": actions,
        "prior_patrol_notes": notes,
    }


def build_account_status(
    *,
    policy: BiliPolicy,
    overridden: bool,
    env_policy: BiliPolicy,
    creds: dict[str, str],
    creds_source: str,
    buvid4_status: str,
    buvid4_attempted_at: Any,
    account: dict[str, Any] | None,
    checked_at: Any,
    cooldown_until: float,
    last_error: str | None,
    recent_runs: list[dict[str, Any]],
    actions_today: int,
    watched_counts: dict[str, int],
    uncertain_actions: int,
    timezone: str,
    has_refresh_token: bool = False,
    refresh_status: str | None = None,
    last_refresh_check_at: float | None = None,
    last_refreshed_at: float | None = None,
    coin_balance: float | None = None,
    auto_followed_count: int = 0,
    owner_dm_cursor: int = 0,
) -> dict[str, Any]:
    """Build the canonical sanitized admin status dictionary."""
    effective_coin = coin_balance
    if effective_coin is None and isinstance(account, dict):
        raw_bal = account.get("coin_balance")
        if (
            isinstance(raw_bal, (int, float))
            and not isinstance(raw_bal, bool)
            and math.isfinite(float(raw_bal))
        ):
            effective_coin = raw_bal
    return {
        "config": policy.model_dump(),
        "source": "sqlite" if overridden else "env",
        "environment": env_policy.model_dump(),
        "credentials": {key: bool(creds.get(key)) for key in CREDENTIAL_KEYS},
        "credential_source": creds_source,
        "buvid4_autofill": {
            "status": "configured" if creds.get("buvid4") else buvid4_status,
            "attempted_at": buvid4_attempted_at,
        },
        "cookie_refresh": {
            "configured": bool(has_refresh_token),
            "status": refresh_status or ("ready" if has_refresh_token else "unconfigured"),
            "last_check_at": last_refresh_check_at,
            "last_refreshed_at": last_refreshed_at,
        },
        "account_mask": mask_account_mid(account),
        "coin_balance": effective_coin,
        "auto_followed_count": max(0, int(auto_followed_count)),
        "owner_dm_cursor": max(0, int(owner_dm_cursor)),
        "checked_at": checked_at,
        "cooldown_until": cooldown_until,
        "last_error": last_error,
        "recent_runs": recent_runs,
        "actions_today": actions_today,
        "watched_count": watched_counts["done"],
        "watch_history_counts": watched_counts,
        "uncertain_actions": uncertain_actions,
        "scheduler": "life_engine",
        "timezone": timezone,
        "heartbeat_supported": False,
    }


async def invoke_guard_callback(
    guard: Callable[[], Any] | None,
    *,
    error_cls: Callable[[str], Exception] = ValueError,
    catch_exceptions: bool = True,
) -> None:
    """Run an optional sync/async revocation guard callback."""
    if guard is None:
        return
    try:
        result = guard()
        if inspect.isawaitable(result):
            result = await result
        if result is False:
            raise error_cls("bili_request_revoked")
    except asyncio.CancelledError:
        raise
    except Exception:
        if not catch_exceptions:
            raise
        raise error_cls("bili_request_revoked") from None


# ---------------------------------------------------------------------------
# Shared protocol mixins (used by both plugins/bilibili & built-in module)
# ---------------------------------------------------------------------------


class BiliPublicProtocolMixin:
    """Shared paced, cached, CN-delegated public Bilibili HTTP protocol."""

    if TYPE_CHECKING:
        _error_cls: type[Exception]
        _rpc_error_types: tuple[type[BaseException], ...]
        _transport_errors: frozenset[str]
        http: httpx.AsyncClient
        lock: asyncio.Lock
        blocked_until: float
        cache: dict[str, tuple[float, dict[str, Any]]]

        def _is_module_enabled(self) -> bool: ...
        def _is_bilibili_enabled(self) -> bool: ...
        def _can_delegate(self) -> bool: ...
        def _fallback_local(self) -> bool: ...
        async def _node_call(self, action: str, params: dict[str, Any]) -> Any: ...
        async def _fetch_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]: ...
        async def _pace_locked(self) -> None: ...

    def _public_clock(self) -> float:
        return time.monotonic()

    def _public_logger(self) -> logging.Logger | None:
        return None

    def _public_allowed_paths(self, *, live: bool) -> frozenset[str] | None:
        return None

    def _public_short_headers(self) -> dict[str, str] | None:
        return None

    def _extract_error(self, exc: BaseException) -> tuple[str, str]:
        return str(exc), str(getattr(exc, "detail", "") or "")

    async def _on_public_result(self, cache_key: str, risk_412: bool) -> None:
        return None

    async def _get(
        self,
        path: str,
        params: dict[str, str],
        cache_key: str,
        ttl: int,
        *,
        live: bool = False,
    ) -> dict[str, Any]:
        allowed_paths = self._public_allowed_paths(live=live)
        if allowed_paths is not None and path not in allowed_paths:
            raise self._error_cls("bili_endpoint_forbidden")
        if not self._is_module_enabled():
            raise self._error_cls("module_disabled")
        if not self._is_bilibili_enabled():
            raise self._error_cls("bilibili_disabled")

        logger = self._public_logger()
        async with self.lock:
            now = self._public_clock()
            if self.blocked_until > now:
                raise self._error_cls("bilibili_circuit_open")
            cached = self.cache.get(cache_key)
            if cached and cached[0] > now:
                return cached[1]
            await self._pace_locked()

            risk_412 = False
            try:
                result: dict[str, Any] | None = None
                if self._can_delegate():
                    try:
                        raw_res = await self._node_call(
                            "bili.public_get", {"path": path, "params": params, "live": live}
                        )
                        result = raw_res if isinstance(raw_res, dict) else None
                    except self._rpc_error_types as exc:
                        code, detail = self._extract_error(exc)
                        if code in self._transport_errors and self._fallback_local():
                            result = None
                        else:
                            target = detail if code == "bili_http_status" else f"{code}:{detail}"
                            risk_412 = _log_public_http_status(target, logger)
                            raise self._error_cls("bilibili_unavailable") from None

                if result is None:
                    origin = LIVE_API_ORIGIN if live else API_ORIGIN
                    result = await self._fetch_json(
                        "GET",
                        origin + path,
                        params=params,
                        headers=build_public_headers(live=live),
                    )

                data, envelope_risk_412 = validate_public_envelope(result, logger=logger)
                if data is None:
                    risk_412 = risk_412 or envelope_risk_412
                    raise self._error_cls("bilibili_unavailable")
            except self._error_cls as exc:
                code, detail = self._extract_error(exc)
                if code in {"module_disabled", "bilibili_disabled", "bilibili_circuit_open"}:
                    raise
                if code == "bili_http_status":
                    risk_412 = _log_public_http_status(detail, logger)
                self.blocked_until = self._public_clock() + CIRCUIT_BREAK_SECONDS
                raise self._error_cls("bilibili_unavailable") from None
            except httpx.HTTPStatusError as exc:
                risk_412 = exc.response.status_code == 412
                if exc.response.status_code in {403, 412, 429} and logger is not None:
                    logger.warning("event=bilibili_http_%d", exc.response.status_code)
                self.blocked_until = self._public_clock() + CIRCUIT_BREAK_SECONDS
                raise self._error_cls("bilibili_unavailable") from None
            except Exception:
                self.blocked_until = self._public_clock() + CIRCUIT_BREAK_SECONDS
                raise self._error_cls("bilibili_unavailable") from None
            finally:
                await self._on_public_result(cache_key, risk_412)

            if len(self.cache) >= PUBLIC_CACHE_MAX_SIZE:
                self.cache.pop(next(iter(self.cache)))
            self.cache[cache_key] = (self._public_clock() + ttl, data)
            return data

    async def _resolve_short_locked(self, url: str, *, allow_delegate: bool) -> str:
        async with self.lock:
            if self.blocked_until > self._public_clock():
                raise self._error_cls("bilibili_circuit_open")
            await self._pace_locked()

            location: str | None = None
            if allow_delegate:
                try:
                    resp = await self._node_call("bili.resolve_short", {"url": url})
                except self._rpc_error_types as exc:
                    code, _ = self._extract_error(exc)
                    if code in self._transport_errors and self._fallback_local():
                        resp = None
                    else:
                        self.blocked_until = self._public_clock() + CIRCUIT_BREAK_SECONDS
                        raise self._error_cls("bilibili_short_link_unavailable") from None
                except Exception:
                    self.blocked_until = self._public_clock() + CIRCUIT_BREAK_SECONDS
                    raise self._error_cls("bilibili_short_link_unavailable") from None

                if resp is not None:
                    if not isinstance(resp, dict):
                        self.blocked_until = self._public_clock() + CIRCUIT_BREAK_SECONDS
                        raise self._error_cls("bilibili_short_link_unavailable")
                    location = str(resp.get("location") or "")

            if location is None:
                stream_kwargs: dict[str, Any] = {"follow_redirects": False}
                headers = self._public_short_headers()
                if headers is not None:
                    stream_kwargs["headers"] = headers
                try:
                    async with self.http.stream("GET", url, **stream_kwargs) as response:
                        if response.status_code not in REDIRECT_STATUS_CODES:
                            self.blocked_until = self._public_clock() + CIRCUIT_BREAK_SECONDS
                            raise self._error_cls("bilibili_short_link_unavailable")
                        location = response.headers.get("location", "")
                except self._error_cls:
                    raise
                except Exception:
                    self.blocked_until = self._public_clock() + CIRCUIT_BREAK_SECONDS
                    raise self._error_cls("bilibili_short_link_unavailable") from None

            bvid = extract_url_bvid(location.strip())
            if not bvid:
                raise self._error_cls("bilibili_short_link_target_forbidden")
            return bvid

    async def live_info(self, room_id: str) -> dict[str, Any]:
        """Fetch sanitized live room status for one numeric room ID."""
        if not isinstance(room_id, str) or not MID_RE.fullmatch(room_id):
            raise self._error_cls("invalid_room_id")
        data = await self._get(
            LIVE_ROOM_INFO_PATH, {"room_id": room_id}, "live:" + room_id, 60, live=True
        )
        return parse_live_info(room_id, data, error_cls=self._error_cls)

    async def live_status(self, room_id: str) -> int:
        """Return integer live_status (0=offline, 1=live, 2=round)."""
        return int((await self.live_info(room_id))["live_status"])


class BiliAccountProtocolMixin:
    """Shared Bilibili account HTTP, WBI/SPI, feed, material, interaction & cover protocol."""

    if TYPE_CHECKING:
        _error_cls: type[Exception]
        _rpc_error_types: tuple[type[BaseException], ...]
        _cover_thumb_error_types: tuple[type[BaseException], ...]
        _account_policy: BiliAccountPolicy

        http: httpx.AsyncClient
        clock: Callable[[], float]
        sleep: Callable[[float], Awaitable[Any]]
        rng: random.Random
        zone: ZoneInfo
        policy: BiliPolicy
        creds: dict[str, str]
        keys: tuple[str, str] | None
        account: dict[str, Any] | None
        blocked_until: float
        credentials_epoch: int
        policy_epoch: int
        last_request: float
        network_lock: asyncio.Lock
        policy_lock: asyncio.Lock
        patrol_context: ContextVar[tuple[int, int] | None]
        public_read_context: ContextVar[tuple[int, Any] | None]

        def _is_module_enabled(self) -> bool: ...
        def _can_delegate(self) -> bool: ...
        def _fallback_local(self) -> bool: ...
        async def _node_call(self, action: str, params: dict[str, Any]) -> Any: ...
        async def _fetch_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]: ...
        async def _risk(self, reason: str) -> None: ...
        async def _ensure_buvid4_locked(self) -> None: ...
        async def nav(self) -> dict[str, str]: ...
        def _get_blocked_candidates(
            self, bvids: list[str], now: float
        ) -> set[str] | Awaitable[set[str]]: ...
        def _max_context_bytes(self) -> int: ...
        async def _check_patrol_budget(self) -> None: ...
        async def _is_patrol_hard_stopped(self) -> bool: ...
        async def _count_day_actions(self, day: str) -> int: ...
        async def _begin_interaction_action(
            self, bvid: str, kind: str, daily_limit: int
        ) -> tuple[str, Any]: ...
        async def _finish_interaction_action(
            self, token: Any, bvid: str, kind: str, status: str
        ) -> None: ...

    def local(self, now: float | None = None) -> datetime:
        return datetime.fromtimestamp(self.clock() if now is None else now, self.zone)

    def _has_prior_request(self) -> bool:
        return bool(self.last_request)

    def _mark_requested(self) -> None:
        self.last_request = time.monotonic()

    def _extract_error(self, exc: BaseException) -> tuple[str, str]:
        return str(exc), str(getattr(exc, "detail", "") or "")

    def _payload_size(self, obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8"))

    def _ensure_current(self, *, epoch: int | None = None, allow_cooldown: bool = False) -> None:
        if not self._is_module_enabled():
            raise self._error_cls("module_disabled")
        if not allow_cooldown and self.blocked_until > self.clock():
            raise self._error_cls("bili_account_cooling_down")
        if epoch is not None and epoch != self.credentials_epoch:
            raise self._error_cls("bili_settings_changed")
        public = self.public_read_context.get()
        if public is not None and public[0] != self.credentials_epoch:
            raise self._error_cls("bili_settings_changed")
        context = self.patrol_context.get()
        if context is not None and (
            not self.policy.enabled or context != (self.policy_epoch, self.credentials_epoch)
        ):
            raise self._error_cls("bili_settings_changed")

    async def _ensure_request_current(self) -> None:
        self._ensure_current()
        public = self.public_read_context.get()
        if public is not None and public[1] is not None:
            await invoke_guard_callback(public[1], error_cls=self._error_cls, catch_exceptions=True)
        self._ensure_current()

    def _headers(
        self, *, subtitle: bool = False, origin: str = "api", anonymous: bool = False
    ) -> dict[str, str]:
        creds = {} if anonymous else self.creds
        return build_bili_headers(creds, subtitle=subtitle, origin=origin, user_agent=USER_AGENT)

    async def _pace_request(self) -> None:
        if self._has_prior_request():
            delay = max(0.0, self.rng.uniform(2, 6) - (time.monotonic() - self.last_request))
            if self._account_policy.always_sleep_on_pace or delay > 0:
                await self.sleep(delay)
        await self._ensure_request_current()
        self._mark_requested()

    async def _delegated_bili_request(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        post: dict[str, Any] | None = None,
        subtitle: bool = False,
        origin: str = "api",
        cookies: dict[str, str],
    ) -> dict[str, Any] | None:
        """Run one ``bili.request`` RPC via CN node; return None when local fallback applies."""
        pol = self._account_policy
        rpc_params: dict[str, Any] = {
            "method": "POST" if post is not None else "GET",
            "path": path,
            "params": params or {},
            "post": post,
            "subtitle": bool(subtitle),
            "cookies": cookies,
        }
        if origin != "api":
            rpc_params["origin"] = origin
        try:
            res = await self._node_call("bili.request", rpc_params)
        except self._rpc_error_types as exc:
            code, detail = self._extract_error(exc)
            if code in pol.transport_errors:
                if (post is None or code in pol.post_fallback_errors) and self._fallback_local():
                    return None
                raise self._error_cls("bili_account_unavailable") from None
            if code == "bili_http_status" or code.startswith("bili_http_status"):
                risk_reason = classify_delegated_http_status_risk(
                    code,
                    detail,
                    policy=pol,
                    subtitle=subtitle,
                    has_session_cookie=bool(cookies.get("sessdata")),
                )
                if risk_reason is not None:
                    await self._risk(risk_reason)
                raise self._error_cls("bili_account_unavailable") from None
            raise self._error_cls("bili_account_unavailable") from None
        except (httpx.HTTPError, ValueError):
            raise self._error_cls("bili_account_unavailable") from None
        except Exception:
            if not pol.catch_all_delegated_exceptions:
                raise
            raise self._error_cls("bili_account_unavailable") from None

        envelope = res.get("envelope") if isinstance(res, dict) else None
        if not isinstance(envelope, dict):
            raise self._error_cls("bili_account_unavailable")
        return envelope

    async def _fetch_spi_buvid4(self) -> tuple[str, str]:
        """Fetch and parse ``/x/frontend/finger/spi`` under ``network_lock``."""
        pol = self._account_policy
        obj: dict[str, Any] | None = None
        try:
            if self._can_delegate():
                obj = await self._delegated_bili_request(
                    SPI_PATH, cookies={k: v for k, v in self.creds.items() if v}
                )
            if obj is None:
                obj = await self._fetch_json(
                    "GET",
                    API_ORIGIN + SPI_PATH,
                    headers=self._headers(),
                    max_bytes=16384,
                    timeout=5,
                    follow_redirects=False,
                )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in pol.risk_http_statuses:
                await self._risk("bili_account_risk")
            obj = None
        except self._error_cls as exc:
            if self._extract_error(exc)[0] in RISK_CODES:
                raise
            obj = None
        except (httpx.HTTPError, ValueError, RecursionError):
            obj = None
        finally:
            self._mark_requested()

        await self._ensure_request_current()
        if obj is None:
            return "unavailable", ""
        risk_reason, status, value = parse_spi_buvid4_response(obj)
        if risk_reason is not None:
            await self._risk(risk_reason)
        return status, value

    async def _guarded_credentials_snapshot(
        self, guard: Callable[[], Any] | None = None
    ) -> dict[str, str]:
        """Refresh ``buvid4`` if missing under ``network_lock`` with revocation guard checks."""

        async def valid() -> None:
            await self._ensure_request_current()
            await invoke_guard_callback(guard, error_cls=self._error_cls, catch_exceptions=False)
            await self._ensure_request_current()

        await valid()
        async with self.network_lock:
            await valid()
            await self._ensure_buvid4_locked()
            await valid()
            return dict(self.creds)

    async def _request(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        post: dict[str, Any] | None = None,
        subtitle: bool = False,
        origin: str = "api",
    ) -> dict[str, Any]:
        pol = self._account_policy
        public = self.public_read_context.get() is not None
        validate_bili_request_target(
            path,
            post=post,
            subtitle=subtitle,
            public=public,
            origin=origin,
            error_cls=self._error_cls,
        )
        await self._ensure_request_current()
        async with self.network_lock:
            await self._ensure_request_current()
            if not self.creds["sessdata"] and not public:
                raise self._error_cls("bili_credentials_missing")
            if not subtitle:
                await self._ensure_buvid4_locked()
            await self._pace_request()
            anonymous = public and not self.creds["sessdata"]
            headers = self._headers(subtitle=subtitle, origin=origin, anonymous=anonymous)
            url = path if subtitle else API_ORIGINS[origin] + path
            try:
                obj: dict[str, Any] | None = None
                if self._can_delegate():
                    req_cookies = select_request_cookies(
                        self.creds, subtitle=subtitle, public=public
                    )
                    obj = await self._delegated_bili_request(
                        path,
                        params,
                        post=post,
                        subtitle=subtitle,
                        origin=origin,
                        cookies=req_cookies,
                    )
                if obj is None:
                    obj = await self._fetch_json(
                        "POST" if post is not None else "GET",
                        url,
                        params=params,
                        headers=headers,
                        data=post,
                        max_bytes=524288,
                        follow_redirects=False,
                    )
            except httpx.HTTPStatusError as exc:
                risk_reason = classify_http_status_risk(
                    exc.response.status_code,
                    policy=pol,
                    subtitle=subtitle,
                    has_session_cookie=not anonymous,
                )
                if risk_reason is not None:
                    await self._risk(risk_reason)
                raise self._error_cls("bili_account_unavailable") from None
            except self._error_cls:
                raise
            except (httpx.HTTPError, ValueError):
                raise self._error_cls("bili_account_unavailable") from None
            finally:
                self._mark_requested()

            if subtitle and pol.skip_subtitle_envelope_risk:
                await self._ensure_request_current()
                return obj

            anonymous_nav = is_anonymous_nav_wbi_response(
                obj,
                public=public,
                has_session_cookie=bool(self.creds["sessdata"]),
                subtitle=subtitle,
                is_post=post is not None,
                path=path,
            )
            risk_reason = classify_envelope_risk(obj, anonymous_nav=anonymous_nav)
            if risk_reason is not None:
                await self._risk(risk_reason)
            await self._ensure_request_current()
            if subtitle:
                return obj
            if obj.get("code") != 0 and not anonymous_nav:
                raise self._error_cls("bili_account_upstream_error")
            data = obj.get("data")
            return data if isinstance(data, dict) else {}

    async def fetch_cover_thumbnail(self, cover_url: str) -> dict[str, Any] | None:
        """Fetch a bounded JPEG cover thumbnail via CN node when online."""
        if (
            not self._is_module_enabled()
            or not validate_cover_thumbnail_url(cover_url)
            or not self._can_delegate()
        ):
            return None
        try:
            res = await self._node_call("bili.cover_thumb", {"url": cover_url})
        except self._cover_thumb_error_types:
            return None
        return validate_cover_thumbnail_response(res)

    async def _fetch_danmaku_local(
        self, cid: int, duration: float | None, *, public: bool = False
    ) -> dict[str, Any] | None:
        """Local fallback fetching up to 2 ``seg.so`` protobuf segments and summarizing them."""
        pol = self._account_policy
        seg_count = 2 if (duration is not None and duration > 360.0) else 1
        all_elems: list[dict[str, Any]] = []
        anonymous = public and not self.creds.get("sessdata")

        for seg_idx in range(1, seg_count + 1):
            await self._ensure_request_current()
            async with self.network_lock:
                await self._ensure_request_current()
                await self._pace_request()
                headers = self._headers(subtitle=False, origin="api", anonymous=anonymous)
                try:
                    async with self.http.stream(
                        "GET",
                        API_ORIGIN + DANMAKU_SEG_PATH,
                        params={"type": 1, "oid": cid, "segment_index": seg_idx},
                        headers=headers,
                        follow_redirects=False,
                    ) as response:
                        if 300 <= response.status_code < 400:
                            break
                        if response.status_code >= 400:
                            risk_reason = classify_http_status_risk(
                                response.status_code,
                                policy=pol,
                                subtitle=False,
                                has_session_cookie=not anonymous,
                            )
                            if risk_reason is not None:
                                await self._risk(risk_reason)
                            break
                        buf = bytearray()
                        async for chunk in response.aiter_bytes():
                            buf.extend(chunk)
                            if len(buf) > MAX_SEG_BYTES:
                                buf.clear()
                                break
                        raw = bytes(buf)
                except self._error_cls:
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception:
                    break
                finally:
                    self._mark_requested()

            if not raw:
                break
            parsed = parse_dm_seg_mobile_reply(raw)
            if not parsed:
                break
            all_elems.extend(parsed)

        if not all_elems:
            return None
        return summarize_danmaku(all_elems, duration=duration, max_items=20)

    async def _fetch_danmaku_highlights(
        self, cid: int, duration: float | None, *, public: bool = False
    ) -> dict[str, Any] | None:
        """Sample danmaku highlights via CN node or local protobuf fallback."""
        pol = self._account_policy
        if self._can_delegate():
            req_cookies = select_request_cookies(self.creds, subtitle=False, public=public)
            payload: dict[str, Any] = {"cid": cid, "max_items": 20, "cookies": req_cookies}
            if duration is not None:
                payload["duration"] = duration
            try:
                res = await self._node_call("bili.danmaku_sample", payload)
                return normalize_danmaku_highlights(res, max_items=20)
            except self._rpc_error_types as exc:
                code, _ = self._extract_error(exc)
                if code in RISK_CODES:
                    await self._risk(code)
                if code in pol.transport_errors and self._fallback_local():
                    return await self._fetch_danmaku_local(cid, duration, public=public)
                return None
            except Exception:
                return None
        return await self._fetch_danmaku_local(cid, duration, public=public)

    async def _fetch_nav_identity(self) -> tuple[int, str, tuple[str, str], float | None]:
        """Call ``/x/web-interface/nav`` -> ``(epoch, mid, wbi_keys, coin_balance)``."""
        epoch = self.credentials_epoch
        data = await self._request(NAV_PATH)
        self._ensure_current(epoch=epoch)
        risk_reason, mid, keys, coin_balance = parse_nav_account(data, error_cls=self._error_cls)
        if risk_reason is not None:
            await self._risk(risk_reason)
        assert keys is not None
        return epoch, mid, keys, coin_balance

    async def candidates(self) -> list[dict[str, Any]]:
        """Collect deduplicated candidate videos from home feed and subscribed dynamic feed."""
        self._ensure_current()
        feed = await self._request(
            RCMD_FEED_PATH,
            wbi_sign(RCMD_FEED_PARAMS, self.keys, self.clock(), error_cls=self._error_cls),
        )
        dyn_params = (
            dict(DYNAMIC_FEED_ALL_PARAMS)
            if self.policy.enable_rich_dynamics
            else dict(DYNAMIC_FEED_PARAMS)
        )
        dynamic = await self._request(DYNAMIC_FEED_PATH, dyn_params)
        self._last_rich_dynamics: list[dict[str, Any]] = (
            parse_rich_dynamics(dynamic, limit=12) if self.policy.enable_rich_dynamics else []
        )
        found = parse_rcmd_feed_candidates(feed)
        found.update(parse_dynamic_feed_candidates(dynamic))
        seen_or_coro = self._get_blocked_candidates(list(found), self.clock())
        seen = await seen_or_coro if inspect.isawaitable(seen_or_coro) else seen_or_coro
        return [v for k, v in found.items() if k not in seen][:15]

    async def material(
        self, bvid: str, *, page: int = 1, lightweight: bool = False
    ) -> tuple[int, dict[str, Any]]:
        """Collect bounded metadata, pages/season, subtitles, comments, sub-replies & danmaku."""
        self._ensure_current()
        if not isinstance(bvid, str) or not BVID_RE.fullmatch(bvid):
            raise self._error_cls("invalid_bvid")
        info = await self._request(VIEW_PATH, {"bvid": bvid})
        if lightweight and (
            info.get("state", 0) != 0
            or info.get("is_upower_exclusive")
            or info.get("need_pay")
            or (isinstance(info.get("rights"), dict) and info["rights"].get("pay"))
        ):
            raise self._error_cls("bili_restricted_material")
        aid, default_cid, default_duration, cover_url = parse_view_info(
            bvid, info, error_cls=self._error_cls
        )
        cid, page_duration, page_info = extract_view_pages_and_cid(info, default_cid, page=page)
        duration = page_duration if page_duration is not None else default_duration
        season_info = extract_season_info(info)
        up_mid, up_name = extract_view_owner(info)

        in_patrol = self.patrol_context.get() is not None
        transcript, complete, subtitle_status = "", False, "missing"
        subtitles: list[Any] = []
        try:
            player = await self._request(
                PLAYER_WBI_PATH,
                wbi_sign(
                    {"bvid": bvid, "cid": cid}, self.keys, self.clock(), error_cls=self._error_cls
                ),
            )
            subtitles = (player.get("subtitle") or {}).get("subtitles") or []
        except self._error_cls as exc:
            if in_patrol or self._extract_error(exc)[0] not in ACCOUNT_UNAVAILABLE_ERRORS:
                raise
            subtitles, subtitle_status = [], "unavailable"

        sub_url = select_subtitle_url(subtitles, error_cls=self._error_cls)
        if sub_url is not None:
            try:
                body = await self._request(sub_url, subtitle=True)
                transcript, complete, subtitle_status = subtitle_text(body, duration)
            except self._error_cls as exc:
                if in_patrol or self._extract_error(exc)[0] not in SUBTITLE_UNAVAILABLE_ERRORS:
                    raise
                subtitle_status = "unavailable"

        comments: list[str] = []
        comment_sub_replies: list[dict[str, Any]] = []
        missing_sub_roots: list[tuple[int, str]] = []
        try:
            replies = await self._request(
                REPLY_PATH, {"type": 1, "oid": aid, "sort": 1, "ps": 5, "pn": 1}
            )
            comments = parse_hot_comments(replies)
            if self.policy.enable_sub_replies and not lightweight:
                comment_sub_replies, missing_sub_roots = parse_inline_sub_replies(replies)
        except self._error_cls as exc:
            if self._extract_error(exc)[0] not in ACCOUNT_UNAVAILABLE_ERRORS:
                raise

        if self.policy.enable_sub_replies and missing_sub_roots:
            for rpid, root_msg in missing_sub_roots[:2]:
                try:
                    sub_data = await self._request(
                        REPLY_SUB_PATH,
                        {"type": 1, "oid": aid, "root": rpid, "ps": 3, "pn": 1},
                    )
                except self._error_cls as exc:
                    if self._extract_error(exc)[0] not in ACCOUNT_UNAVAILABLE_ERRORS:
                        raise
                    continue
                subs = parse_sub_reply_items(sub_data.get("replies"), max_subs=3)
                if subs:
                    comment_sub_replies.append({"root": root_msg, "replies": subs})

        danmaku_highlights: dict[str, Any] | None = None
        if self.policy.enable_danmaku:
            danmaku_highlights = await self._fetch_danmaku_highlights(
                cid, duration, public=self.public_read_context.get() is not None
            )

        mat = build_video_material(
            bvid=bvid,
            cid=cid,
            info=info,
            duration=duration,
            transcript=transcript,
            complete=complete,
            subtitle_status=subtitle_status,
            comments=comments,
            cover_url=cover_url,
            include_cid_and_cover=self._account_policy.include_cid_and_cover_in_material,
            page_info=page_info,
            season_info=season_info,
            up_mid=up_mid,
            up_name=up_name,
            danmaku_highlights=danmaku_highlights,
            comment_sub_replies=comment_sub_replies or None,
        )
        if lightweight:
            mat["pubdate"] = info.get("pubdate")
            mat["tags"] = info.get("tags") or [info.get("tname")]
            return aid, mat
        up_cache = getattr(self, "_last_material_up", None)
        if not isinstance(up_cache, dict):
            up_cache = {}
            self._last_material_up = up_cache
        if len(up_cache) >= 32:
            up_cache.pop(next(iter(up_cache)))
        up_cache[bvid] = (up_mid, up_name, str(mat.get("title") or "")[:80])
        return aid, mat

    async def public_material(
        self, video: Any, guard: Callable[[], Any] | None = None, *, page: int = 1
    ) -> dict[str, Any]:
        """Read one validated public video without enabling autonomous account patrol."""
        bvid, fallback = build_public_material_fallback(
            video,
            error_cls=self._error_cls,
            validate_bvid=self._account_policy.validate_bvid_in_public_material,
        )
        effective_page = page
        if effective_page == 1 and isinstance(video, dict):
            raw_p = video.get("page")
            if isinstance(raw_p, int) and not isinstance(raw_p, bool) and 1 <= raw_p <= 999:
                effective_page = raw_p
        token = self.public_read_context.set((self.credentials_epoch, guard))
        try:
            await self._ensure_request_current()
            if self.creds["sessdata"]:
                await self.nav()
            else:
                data = await self._request(NAV_PATH)
                await self._ensure_request_current()
                self.keys = wbi_keys(data, error_cls=self._error_cls)
            _, mat = await self.material(bvid, page=effective_page)
            await self._ensure_request_current()
            return mat
        except self._error_cls as exc:
            code = self._extract_error(exc)[0]
            if code not in PUBLIC_DEGRADE_ERRORS:
                raise
            await self._ensure_request_current()
            fallback["material_error"] = code
            return fallback
        except (KeyError, TypeError, ValueError, AttributeError):
            await self._ensure_request_current()
            fallback["material_error"] = "bili_public_schema_changed"
            return fallback
        finally:
            self.public_read_context.reset(token)

    async def _ensure_wbi_keys_for_read(self) -> tuple[str, str]:
        if self.keys is not None:
            return self.keys
        if self.creds.get("sessdata"):
            await self.nav()
            assert self.keys is not None
            return self.keys
        data = await self._request(NAV_PATH)
        self.keys = wbi_keys(data, error_cls=self._error_cls)
        return self.keys

    async def search(
        self,
        keyword: str,
        *,
        search_type: str = "video",
        page: int = 1,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Run WBI-signed read-only Bilibili search (``video`` or ``bili_user``)."""
        self._ensure_current()
        if not self.policy.allow_search:
            raise self._error_cls("bili_search_disabled")
        cleaned_kw = clean_bili_text(keyword)[:80]
        if not cleaned_kw:
            raise self._error_cls("invalid_search_keyword")
        st = str(search_type or "video").strip()
        if st not in {"video", "bili_user"}:
            raise self._error_cls("invalid_search_type")
        p = max(1, min(int(page), 5)) if isinstance(page, int) and not isinstance(page, bool) else 1
        max_limit = 12 if st == "video" else 10
        cap = (
            max(1, min(int(limit), max_limit))
            if isinstance(limit, int) and not isinstance(limit, bool)
            else 10
        )

        token = self.public_read_context.set((self.credentials_epoch, None))
        try:
            keys = await self._ensure_wbi_keys_for_read()
            signed = wbi_sign(
                {"search_type": st, "keyword": cleaned_kw, "page": p},
                keys,
                self.clock(),
                error_cls=self._error_cls,
            )
            data = await self._request(SEARCH_TYPE_PATH, signed)
        finally:
            self.public_read_context.reset(token)
        items = parse_search_results(data, search_type=st, limit=cap)
        return {"keyword": cleaned_kw, "search_type": st, "page": p, "items": items}

    async def trending(self, *, rid: int | str | None = None, limit: int = 15) -> dict[str, Any]:
        """Fetch read-only Bilibili popular feed or allowlisted ranking partition."""
        self._ensure_current()
        cap = (
            max(1, min(int(limit), 20))
            if isinstance(limit, int) and not isinstance(limit, bool)
            else 15
        )
        token = self.public_read_context.set((self.credentials_epoch, None))
        try:
            if rid is None or (isinstance(rid, str) and not rid.strip()):
                data = await self._request(POPULAR_PATH, {"pn": 1, "ps": cap})
                return {
                    "source": "popular",
                    "rid": None,
                    "label": "综合热门",
                    "items": parse_trending_feed(data, limit=cap),
                }
            resolved = resolve_ranking_rid(rid)
            if resolved is None:
                raise self._error_cls("invalid_ranking_rid")
            data = await self._request(RANKING_PATH, {"rid": resolved, "type": "all"})
            return {
                "source": "ranking",
                "rid": resolved,
                "label": RANKING_RID_NAMES.get(resolved, str(resolved)),
                "items": parse_trending_feed(data, limit=cap),
            }
        finally:
            self.public_read_context.reset(token)

    async def browse(self, kind: str, *, media_id: str = "", limit: int = 15) -> dict[str, Any]:
        """Read-only browse of toview, favorites, history, live_following, or rich_dynamics."""
        self._ensure_current()
        clean_kind = str(kind or "").strip()
        if clean_kind not in _BROWSE_KINDS:
            raise self._error_cls("invalid_browse_kind")
        cap = (
            max(1, min(int(limit), 20))
            if isinstance(limit, int) and not isinstance(limit, bool)
            else 15
        )
        if clean_kind == "toview":
            data = await self._request(TOVIEW_PATH)
            return {"kind": "toview", "items": parse_toview_list(data, limit=min(20, cap))}
        if clean_kind == "favorites":
            clean_mid = str(media_id or "").strip()
            if clean_mid:
                if not MID_RE.fullmatch(clean_mid):
                    raise self._error_cls("invalid_media_id")
                data = await self._request(
                    FAV_RESOURCE_LIST_PATH,
                    {"media_id": clean_mid, "pn": 1, "ps": min(15, cap)},
                )
                return {
                    "kind": "favorites",
                    "media_id": clean_mid,
                    "items": parse_fav_items(data, limit=min(15, cap)),
                }
            if not self.account or not self.account.get("mid"):
                await self.nav()
            assert self.account is not None
            folders_data = await self._request(FAV_FOLDERS_PATH, {"up_mid": self.account["mid"]})
            folders = parse_fav_folders(folders_data)
            target_fid = self.policy.favorite_folder_id or (folders[0]["id"] if folders else "")
            items: list[dict[str, Any]] = []
            if target_fid:
                res_data = await self._request(
                    FAV_RESOURCE_LIST_PATH,
                    {"media_id": target_fid, "pn": 1, "ps": min(15, cap)},
                )
                items = parse_fav_items(res_data, limit=min(15, cap))
            return {
                "kind": "favorites",
                "media_id": target_fid,
                "folders": folders,
                "items": items,
            }
        if clean_kind == "history":
            data = await self._request(HISTORY_CURSOR_PATH, {"ps": min(15, cap), "type": "archive"})
            return {"kind": "history", "items": parse_watch_history(data, limit=min(15, cap))}
        if clean_kind == "live_following":
            data = await self._request(
                LIVE_FOLLOWING_PATH, {"page": 1, "page_size": min(15, cap)}, origin="live"
            )
            return {
                "kind": "live_following",
                "items": parse_live_following(data, limit=min(15, cap)),
            }
        data = await self._request(DYNAMIC_FEED_PATH, dict(DYNAMIC_FEED_ALL_PARAMS))
        return {"kind": "rich_dynamics", "items": parse_rich_dynamics(data, limit=min(12, cap))}

    def _bounded(self, payload: dict[str, Any]) -> dict[str, Any]:
        return bound_patrol_payload(
            payload,
            max_bytes=self._max_context_bytes(),
            size_fn=self._payload_size,
            error_cls=self._error_cls,
        )

    async def _ensure_patrol_preflight(self) -> None:
        if not self._is_module_enabled():
            raise self._error_cls("module_disabled")
        if not self.policy.enabled:
            raise self._error_cls("bili_autonomous_disabled")
        if not self.creds.get("sessdata"):
            raise self._error_cls("bili_credentials_missing")
        if self.blocked_until > self.clock():
            raise self._error_cls("bili_account_cooling_down")
        await self._check_patrol_budget()

    def _get_coin_balance(self) -> float | None:
        if isinstance(self.account, dict):
            raw = self.account.get("coin_balance")
            if (
                isinstance(raw, (int, float))
                and not isinstance(raw, bool)
                and math.isfinite(float(raw))
            ):
                return float(raw)
        return None

    async def _on_coin_spent(self, spent: int) -> None:
        if isinstance(self.account, dict):
            bal = self._get_coin_balance()
            if bal is not None:
                self.account["coin_balance"] = max(0.0, round(bal - spent, 2))

    async def _count_day_actions_by_kinds(
        self, day: str, kinds: frozenset[str] | None = None
    ) -> int:
        return await self._count_day_actions(day)

    async def _begin_kind_interaction_action(
        self,
        target: str,
        kind: str,
        daily_limit: int,
        *,
        limit_kinds: frozenset[str] | None = None,
    ) -> tuple[str, Any]:
        return await self._begin_interaction_action(target, kind, daily_limit)

    async def _count_active_auto_follows(self) -> int:
        return 0

    async def _record_auto_follow(
        self, *, mid: str, uname: str, reason: str, source_bvid: str
    ) -> None:
        return None

    async def _interaction(
        self,
        bvid: str,
        aid: int,
        pick: Pick,
        epoch: int,
        *,
        up_mid: str = "",
        up_name: str = "",
        reason: str = "",
    ) -> None:
        like_fav_kinds = frozenset({"like", "favorite"})
        relation_cache: dict[str, Any] | None = None

        for kind, requested, path, data in interaction_specs(aid, pick):
            async with self.policy_lock:
                self._ensure_current(epoch=epoch)
                cfg = self.policy
                if (
                    not cfg.enabled
                    or not requested
                    or not getattr(cfg, "allow_" + kind)
                    or epoch != self.credentials_epoch
                ):
                    continue
                if not self.creds["bili_jct"]:
                    raise self._error_cls("bili_csrf_missing")
                if await self._is_patrol_hard_stopped():
                    raise self._error_cls("budget_hard_stop")
                day = self.local().date().isoformat()
                if (
                    await self._count_day_actions_by_kinds(day, like_fav_kinds)
                    >= cfg.daily_action_limit
                ):
                    break
                if kind == "like":
                    relation_cache = await self._request(RELATION_PATH, {"bvid": bvid})
                    if relation_cache.get("like"):
                        continue
                if kind == "favorite":
                    if not self.account or not self.account.get("mid"):
                        raise self._error_cls("bili_account_schema_changed")
                    folders = await self._request(
                        FAV_FOLDERS_PATH,
                        {"up_mid": self.account["mid"], "type": 2, "rid": aid},
                    )
                    verify_favorite_folder_owned(
                        folders, cfg.favorite_folder_id, error_cls=self._error_cls
                    )
                    data["add_media_ids"] = cfg.favorite_folder_id
                    data["del_media_ids"] = ""
                outcome, token = await self._begin_kind_interaction_action(
                    bvid, kind, cfg.daily_action_limit, limit_kinds=like_fav_kinds
                )
                if outcome == "skip":
                    continue
                if outcome == "limit":
                    break
                post_data = {**data, "csrf": self.creds["bili_jct"]}
                try:
                    await self._request(path, post=post_data)
                except BaseException:
                    await self._finish_interaction_action(token, bvid, kind, "uncertain")
                    raise
                await self._finish_interaction_action(token, bvid, kind, "done")

        # Tier 2: Coin (independent daily cap + coin balance reserve guard)
        if pick.coin:
            coin_kinds = frozenset({"coin"})
            async with self.policy_lock:
                self._ensure_current(epoch=epoch)
                cfg = self.policy
                if cfg.enabled and cfg.allow_coin and epoch == self.credentials_epoch:
                    if not self.creds["bili_jct"]:
                        raise self._error_cls("bili_csrf_missing")
                    if await self._is_patrol_hard_stopped():
                        raise self._error_cls("budget_hard_stop")
                    day = self.local().date().isoformat()
                    bal = self._get_coin_balance()
                    if (
                        bal is not None
                        and bal >= cfg.min_coin_balance_reserve + cfg.coin_multiply
                        and await self._count_day_actions_by_kinds(day, coin_kinds)
                        < cfg.daily_coin_limit
                    ):
                        if relation_cache is None:
                            relation_cache = await self._request(RELATION_PATH, {"bvid": bvid})
                        if not relation_cache.get("coin"):
                            outcome, token = await self._begin_kind_interaction_action(
                                bvid, "coin", cfg.daily_coin_limit, limit_kinds=coin_kinds
                            )
                            if outcome == "ok":
                                post_data = {
                                    "aid": aid,
                                    "multiply": cfg.coin_multiply,
                                    "select_like": 0,
                                    "csrf": self.creds["bili_jct"],
                                }
                                try:
                                    await self._request(COIN_ADD_PATH, post=post_data)
                                except BaseException:
                                    await self._finish_interaction_action(
                                        token, bvid, "coin", "uncertain"
                                    )
                                    raise
                                await self._finish_interaction_action(token, bvid, "coin", "done")
                                await self._on_coin_spent(cfg.coin_multiply)

        # Tier 2: Controlled UP Follow (independent daily cap + total auto-follow cap)
        if not up_mid:
            cached_up = getattr(self, "_last_material_up", {}).get(bvid)
            if isinstance(cached_up, tuple) and len(cached_up) == 3:
                up_mid, up_name, cached_reason = cached_up
                if not reason:
                    reason = cached_reason
        if pick.follow_up and MID_RE.fullmatch(str(up_mid or "")):
            follow_kinds = frozenset({"follow"})
            target_mid = str(up_mid)
            async with self.policy_lock:
                self._ensure_current(epoch=epoch)
                cfg = self.policy
                self_mid = str((self.account or {}).get("mid") or "")
                if (
                    cfg.enabled
                    and cfg.allow_follow
                    and epoch == self.credentials_epoch
                    and target_mid != self_mid
                ):
                    if not self.creds["bili_jct"]:
                        raise self._error_cls("bili_csrf_missing")
                    if await self._is_patrol_hard_stopped():
                        raise self._error_cls("budget_hard_stop")
                    day = self.local().date().isoformat()
                    if (
                        await self._count_day_actions_by_kinds(day, follow_kinds)
                        < cfg.daily_follow_limit
                        and await self._count_active_auto_follows() < cfg.max_auto_follow_total
                    ):
                        rel = await self._request(USER_RELATION_PATH, {"fid": target_mid})
                        if rel.get("attribute") not in {2, 6}:
                            target_key = f"up:{target_mid}"
                            outcome, token = await self._begin_kind_interaction_action(
                                target_key,
                                "follow",
                                cfg.daily_follow_limit,
                                limit_kinds=follow_kinds,
                            )
                            if outcome == "ok":
                                post_data = {
                                    "fid": target_mid,
                                    "act": 1,
                                    "re_src": 11,
                                    "csrf": self.creds["bili_jct"],
                                }
                                try:
                                    await self._request(RELATION_MODIFY_PATH, post=post_data)
                                except BaseException:
                                    await self._finish_interaction_action(
                                        token, target_key, "follow", "uncertain"
                                    )
                                    raise
                                await self._finish_interaction_action(
                                    token, target_key, "follow", "done"
                                )
                                await self._record_auto_follow(
                                    mid=target_mid,
                                    uname=clean_bili_text(up_name)[:50],
                                    reason=clean_bili_text(reason)[:160],
                                    source_bvid=bvid,
                                )


__all__ = [
    "ACCOUNT_UNAVAILABLE_ERRORS",
    "BUILTIN_ACCOUNT_POLICY",
    "CDN_DECOUPLED_RISK_HTTP_STATUSES",
    "CIRCUIT_BREAK_SECONDS",
    "COIN_ADD_PATH",
    "COIN_TODAY_EXP_PATH",
    "DEFAULT_RISK_HTTP_STATUSES",
    "DYNAMIC_FEED_ALL_PARAMS",
    "DYNAMIC_FEED_PARAMS",
    "DYNAMIC_FEED_PATH",
    "FAV_DEAL_PATH",
    "FAV_FOLDERS_PATH",
    "FAV_RESOURCE_LIST_PATH",
    "HISTORY_CURSOR_PATH",
    "LIKE_PATH",
    "LIVE_API_PATHS",
    "LIVE_FOLLOWING_PATH",
    "LIVE_ROOM_INFO_PATH",
    "MSGFEED_AT_PATH",
    "MSGFEED_LIKE_PATH",
    "MSGFEED_REPLY_PATH",
    "NAV_PATH",
    "NODE_TRANSPORT_ERRORS",
    "PLAYER_WBI_PATH",
    "PLUGIN_ACCOUNT_POLICY",
    "PLUGIN_NODE_TRANSPORT_ERRORS",
    "PLUGIN_POST_FALLBACK_TRANSPORT_ERRORS",
    "POPULAR_PATH",
    "POST_FALLBACK_TRANSPORT_ERRORS",
    "PUBLIC_API_PATHS",
    "PUBLIC_CACHE_MAX_SIZE",
    "PUBLIC_DEFAULT_HEADERS",
    "PUBLIC_RISK_API_CODES",
    "RANKING_PATH",
    "RCMD_FEED_PARAMS",
    "RCMD_FEED_PATH",
    "REDIRECT_STATUS_CODES",
    "RELATION_MODIFY_PATH",
    "RELATION_PATH",
    "REPLY_PATH",
    "REPLY_SUB_PATH",
    "RISK_API_CODES",
    "SEARCH_TYPE_PATH",
    "SILENT_PATROL_FAILURE_REASONS",
    "SPACE_FEED_PATH",
    "SUBTITLE_UNAVAILABLE_ERRORS",
    "TOVIEW_PATH",
    "USER_RELATION_PATH",
    "VC_API_ORIGIN",
    "VC_FETCH_MSGS_PATH",
    "VC_SEND_MSG_PATH",
    "VIEW_PATH",
    "BiliAccountPolicy",
    "BiliAccountProtocolMixin",
    "BiliPublicProtocolMixin",
    "PublicVideo",
    "bound_patrol_payload",
    "build_account_status",
    "build_bili_headers",
    "build_public_headers",
    "build_public_material_fallback",
    "build_video_material",
    "build_watched_event_payload",
    "classify_delegated_http_status_risk",
    "classify_envelope_risk",
    "classify_http_status_risk",
    "extract_season_info",
    "extract_video_tags",
    "extract_view_owner",
    "extract_view_pages_and_cid",
    "format_cookie_header",
    "format_surfed_entry",
    "format_watched_lookup",
    "interaction_specs",
    "invoke_guard_callback",
    "is_anonymous_nav_wbi_response",
    "mask_account_mid",
    "merge_credentials",
    "normalize_cover_url",
    "optional_non_negative_int",
    "parse_coin_balance",
    "parse_dynamic_feed_candidates",
    "parse_fav_folders",
    "parse_fav_items",
    "parse_hot_comments",
    "parse_inbox_notifications",
    "parse_inline_sub_replies",
    "parse_live_following",
    "parse_live_info",
    "parse_nav_account",
    "parse_owner_dm_messages",
    "parse_patrol_selection",
    "parse_public_video",
    "parse_public_video_fields",
    "parse_rcmd_feed_candidates",
    "public_patrol_candidate",
    "parse_rich_dynamics",
    "parse_search_results",
    "parse_space_updates",
    "parse_space_updates_raw",
    "parse_spi_buvid4_response",
    "parse_sub_reply_items",
    "parse_toview_list",
    "parse_trending_feed",
    "parse_view_info",
    "parse_watch_history",
    "select_request_cookies",
    "select_subtitle_url",
    "strip_html_em",
    "strip_legacy_policy_fields",
    "validate_bili_request_target",
    "validate_cover_thumbnail_response",
    "validate_cover_thumbnail_url",
    "validate_public_envelope",
    "verify_favorite_folder_owned",
]
