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
    API_ORIGIN,
    BVID,
    BVID_RE,
    COOKIE_NAMES,
    COVER_URL_RE,
    CREDENTIAL_KEYS,
    GET_PATHS,
    LIVE_API_ORIGIN,
    MAX_COVER_THUMB_BYTES,
    MID_RE,
    POST_PATHS,
    PUBLIC_DEGRADE_ERRORS,
    PUBLIC_READ_PATHS,
    PUBLIC_USER_AGENT,
    RISK_CODES,
    SPI_PATH,
    USER_AGENT,
    BiliPolicy,
    CredentialUpdate,
    Pick,
    Selection,
    clean_bili_text,
    extract_url_bvid,
    has_voucher,
    subtitle_text,
    validate_cookie,
    validate_subtitle_url,
    video_duration,
    wbi_keys,
    wbi_sign,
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
VIEW_PATH = "/x/web-interface/view"
PLAYER_WBI_PATH = "/x/player/wbi/v2"
REPLY_PATH = "/x/v2/reply"
RELATION_PATH = "/x/web-interface/archive/relation"
LIKE_PATH = "/x/web-interface/archive/like"
FAV_FOLDERS_PATH = "/x/v3/fav/folder/created/list-all"
FAV_DEAL_PATH = "/x/v3/fav/resource/deal"
SPACE_FEED_PATH = "/x/polymer/web-dynamic/v1/feed/space"
LIVE_ROOM_INFO_PATH = "/room/v1/Room/get_info"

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


def build_bili_headers(
    creds: dict[str, str], *, subtitle: bool = False, user_agent: str = USER_AGENT
) -> dict[str, str]:
    """Build standard Bilibili API or subtitle-CDN headers."""
    return {
        "Referer": "https://www.bilibili.com/",
        "User-Agent": user_agent,
        "Cookie": format_cookie_header(creds, subtitle=subtitle),
    }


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
    error_cls: Callable[[str], Exception] = ValueError,
) -> None:
    """Enforce read-only public allowlist, subtitle CDN allowlist, and API path allowlists."""
    if public and (post is not None or (not subtitle and path not in PUBLIC_READ_PATHS)):
        raise error_cls("bili_public_read_only")
    if subtitle:
        if post is not None:
            raise error_cls("bili_subtitle_host_forbidden")
        validate_subtitle_url(path, error_cls=error_cls)
    elif path not in (POST_PATHS if post is not None else GET_PATHS):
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


def parse_nav_account(
    data: dict[str, Any], *, error_cls: Callable[[str], Exception] = ValueError
) -> tuple[str | None, str, tuple[str, str] | None]:
    """Validate ``/x/web-interface/nav`` response; returns ``(risk_reason, mid, wbi_keys)``."""
    if data.get("isLogin") is not True:
        return "bili_cookie_expired", "", None
    mid = str(data.get("mid", ""))
    if not MID_RE.fullmatch(mid):
        raise error_cls("bili_account_schema_changed")
    return None, mid, wbi_keys(data, error_cls=error_cls)


def parse_rcmd_feed_candidates(feed: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Parse homepage recommendation feed items into deduplicated candidate dicts."""
    found: dict[str, dict[str, Any]] = {}
    for row in (feed.get("item") or [])[:10]:
        if not isinstance(row, dict) or row.get("goto") != "av":
            continue
        bv = row.get("bvid", "")
        if not isinstance(bv, str) or not BVID_RE.fullmatch(bv):
            continue
        found[bv] = {
            "bvid": bv,
            "title": clean_bili_text(str(row.get("title", "")))[:120],
            "up": clean_bili_text(str((row.get("owner") or {}).get("name", "")))[:50],
            "category": clean_bili_text(str(row.get("tname", "")))[:30],
            "tags": [],
        }
    return found


def parse_dynamic_feed_candidates(dynamic: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Parse subscribed dynamic video feed items into deduplicated candidate dicts."""
    found: dict[str, dict[str, Any]] = {}
    for row in (dynamic.get("items") or [])[:5]:
        if not isinstance(row, dict) or row.get("type") != "DYNAMIC_TYPE_AV":
            continue
        modules = row.get("modules") or {}
        archive = ((modules.get("module_dynamic") or {}).get("major") or {}).get("archive") or {}
        bv = archive.get("bvid", "")
        if not isinstance(bv, str) or not BVID_RE.fullmatch(bv):
            continue
        found[bv] = {
            "bvid": bv,
            "title": clean_bili_text(str(archive.get("title", "")))[:120],
            "up": clean_bili_text(str((modules.get("module_author") or {}).get("name", "")))[:50],
            "category": "关注动态",
            "tags": [],
        }
    return found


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
    if size_fn(payload) > max_bytes and "memory_preferences" in payload:
        payload.pop("memory_preferences", None)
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
) -> dict[str, Any]:
    """Build the canonical sanitized admin status dictionary."""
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
                        headers=dict(PUBLIC_DEFAULT_HEADERS),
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

    def _headers(self, *, subtitle: bool = False) -> dict[str, str]:
        return build_bili_headers(self.creds, subtitle=subtitle, user_agent=USER_AGENT)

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
        cookies: dict[str, str],
    ) -> dict[str, Any] | None:
        """Run one ``bili.request`` RPC via CN node; return None when local fallback applies."""
        pol = self._account_policy
        try:
            res = await self._node_call(
                "bili.request",
                {
                    "method": "POST" if post is not None else "GET",
                    "path": path,
                    "params": params or {},
                    "post": post,
                    "subtitle": bool(subtitle),
                    "cookies": cookies,
                },
            )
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
    ) -> dict[str, Any]:
        pol = self._account_policy
        public = self.public_read_context.get() is not None
        validate_bili_request_target(
            path, post=post, subtitle=subtitle, public=public, error_cls=self._error_cls
        )
        await self._ensure_request_current()
        async with self.network_lock:
            await self._ensure_request_current()
            if not self.creds["sessdata"] and not public:
                raise self._error_cls("bili_credentials_missing")
            if not subtitle:
                await self._ensure_buvid4_locked()
            await self._pace_request()
            headers = self._headers(subtitle=subtitle)
            url = path if subtitle else API_ORIGIN + path
            try:
                obj: dict[str, Any] | None = None
                if self._can_delegate():
                    req_cookies = select_request_cookies(
                        self.creds, subtitle=subtitle, public=public
                    )
                    obj = await self._delegated_bili_request(
                        path, params, post=post, subtitle=subtitle, cookies=req_cookies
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
                    has_session_cookie=not public,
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

    async def _fetch_nav_identity(self) -> tuple[int, str, tuple[str, str]]:
        """Call ``/x/web-interface/nav`` and return validated ``(epoch, mid, wbi_keys)``."""
        epoch = self.credentials_epoch
        data = await self._request(NAV_PATH)
        self._ensure_current(epoch=epoch)
        risk_reason, mid, keys = parse_nav_account(data, error_cls=self._error_cls)
        if risk_reason is not None:
            await self._risk(risk_reason)
        assert keys is not None
        return epoch, mid, keys

    async def candidates(self) -> list[dict[str, Any]]:
        """Collect deduplicated candidate videos from home feed and subscribed dynamic feed."""
        self._ensure_current()
        feed = await self._request(
            RCMD_FEED_PATH,
            wbi_sign(RCMD_FEED_PARAMS, self.keys, self.clock(), error_cls=self._error_cls),
        )
        dynamic = await self._request(DYNAMIC_FEED_PATH, dict(DYNAMIC_FEED_PARAMS))
        found = parse_rcmd_feed_candidates(feed)
        found.update(parse_dynamic_feed_candidates(dynamic))
        seen_or_coro = self._get_blocked_candidates(list(found), self.clock())
        seen = await seen_or_coro if inspect.isawaitable(seen_or_coro) else seen_or_coro
        return [v for k, v in found.items() if k not in seen][:15]

    async def material(self, bvid: str) -> tuple[int, dict[str, Any]]:
        """Collect bounded public video metadata, WBI subtitles, and hot comments."""
        self._ensure_current()
        if not isinstance(bvid, str) or not BVID_RE.fullmatch(bvid):
            raise self._error_cls("invalid_bvid")
        info = await self._request(VIEW_PATH, {"bvid": bvid})
        aid, cid, duration, cover_url = parse_view_info(bvid, info, error_cls=self._error_cls)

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
        try:
            replies = await self._request(
                REPLY_PATH, {"type": 1, "oid": aid, "sort": 1, "ps": 5, "pn": 1}
            )
            comments = parse_hot_comments(replies)
        except self._error_cls as exc:
            if self._extract_error(exc)[0] not in ACCOUNT_UNAVAILABLE_ERRORS:
                raise

        return aid, build_video_material(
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
        )

    async def public_material(
        self, video: Any, guard: Callable[[], Any] | None = None
    ) -> dict[str, Any]:
        """Read one validated public video without enabling autonomous account patrol."""
        bvid, fallback = build_public_material_fallback(
            video,
            error_cls=self._error_cls,
            validate_bvid=self._account_policy.validate_bvid_in_public_material,
        )
        token = self.public_read_context.set((self.credentials_epoch, guard))
        try:
            await self._ensure_request_current()
            if self.creds["sessdata"]:
                await self.nav()
            else:
                data = await self._request(NAV_PATH)
                await self._ensure_request_current()
                self.keys = wbi_keys(data, error_cls=self._error_cls)
            _, mat = await self.material(bvid)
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

    async def _interaction(self, bvid: str, aid: int, pick: Pick, epoch: int) -> None:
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
                if await self._count_day_actions(day) >= cfg.daily_action_limit:
                    return
                if kind == "like":
                    relation = await self._request(RELATION_PATH, {"bvid": bvid})
                    if relation.get("like"):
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
                outcome, token = await self._begin_interaction_action(
                    bvid, kind, cfg.daily_action_limit
                )
                if outcome == "skip":
                    continue
                if outcome == "limit":
                    return
                post_data = {**data, "csrf": self.creds["bili_jct"]}
                try:
                    await self._request(path, post=post_data)
                except BaseException:
                    await self._finish_interaction_action(token, bvid, kind, "uncertain")
                    raise
                await self._finish_interaction_action(token, bvid, kind, "done")


__all__ = [
    "ACCOUNT_UNAVAILABLE_ERRORS",
    "BUILTIN_ACCOUNT_POLICY",
    "CDN_DECOUPLED_RISK_HTTP_STATUSES",
    "CIRCUIT_BREAK_SECONDS",
    "DEFAULT_RISK_HTTP_STATUSES",
    "DYNAMIC_FEED_PARAMS",
    "DYNAMIC_FEED_PATH",
    "FAV_DEAL_PATH",
    "FAV_FOLDERS_PATH",
    "LIKE_PATH",
    "LIVE_API_PATHS",
    "LIVE_ROOM_INFO_PATH",
    "NAV_PATH",
    "NODE_TRANSPORT_ERRORS",
    "PLAYER_WBI_PATH",
    "PLUGIN_ACCOUNT_POLICY",
    "PLUGIN_NODE_TRANSPORT_ERRORS",
    "PLUGIN_POST_FALLBACK_TRANSPORT_ERRORS",
    "POST_FALLBACK_TRANSPORT_ERRORS",
    "PUBLIC_API_PATHS",
    "PUBLIC_CACHE_MAX_SIZE",
    "PUBLIC_DEFAULT_HEADERS",
    "PUBLIC_RISK_API_CODES",
    "RCMD_FEED_PARAMS",
    "RCMD_FEED_PATH",
    "REDIRECT_STATUS_CODES",
    "RELATION_PATH",
    "REPLY_PATH",
    "RISK_API_CODES",
    "SILENT_PATROL_FAILURE_REASONS",
    "SPACE_FEED_PATH",
    "SUBTITLE_UNAVAILABLE_ERRORS",
    "VIEW_PATH",
    "BiliAccountPolicy",
    "BiliAccountProtocolMixin",
    "BiliPublicProtocolMixin",
    "PublicVideo",
    "bound_patrol_payload",
    "build_account_status",
    "build_bili_headers",
    "build_public_material_fallback",
    "build_video_material",
    "build_watched_event_payload",
    "classify_delegated_http_status_risk",
    "classify_envelope_risk",
    "classify_http_status_risk",
    "extract_video_tags",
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
    "parse_dynamic_feed_candidates",
    "parse_hot_comments",
    "parse_live_info",
    "parse_nav_account",
    "parse_patrol_selection",
    "parse_public_video",
    "parse_public_video_fields",
    "parse_rcmd_feed_candidates",
    "parse_space_updates",
    "parse_space_updates_raw",
    "parse_spi_buvid4_response",
    "parse_view_info",
    "select_request_cookies",
    "select_subtitle_url",
    "strip_legacy_policy_fields",
    "validate_bili_request_target",
    "validate_cover_thumbnail_response",
    "validate_cover_thumbnail_url",
    "validate_public_envelope",
    "verify_favorite_folder_owned",
]
