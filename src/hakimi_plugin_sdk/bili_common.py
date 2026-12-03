"""Shared Bilibili constants, URL/BV parsers, WBI helpers, and Pydantic models.

Single source of truth imported by:
- ``hakimi`` kernel modules (``bili_bridge``, ``video_downloader``,
  ``rich_message_parser``, ``gemini``, ``admin_session_routes``, ``bili_account_admin``)
- built-in ``hakimi.modules.platforms.bilibili`` submodule
- standalone ``plugins/bilibili`` remote plugin container

Must remain free of any ``hakimi.*`` imports (stdlib + ``pydantic`` only) so it
works cleanly inside the minimal ``plugins/Dockerfile`` image.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hakimi_plugin_sdk.bili_wbi import (
    MIXIN_KEY_ENC_TAB,
    derive_mixin_key,
    extract_wbi_keys,
    filter_wbi_value,
    wbi_keys,
    wbi_sign,
)

# ---------------------------------------------------------------------------
# Identifiers, URLs, API origins & allowlists
# ---------------------------------------------------------------------------

BVID = r"BV[1-9A-HJ-NP-Za-km-z]{10}"
BVID_RE = re.compile(rf"^{BVID}$")
BV_RE = re.compile(rf"(?<![A-Za-z0-9])({BVID})(?![A-Za-z0-9])")
MID_RE = re.compile(r"^[1-9][0-9]{0,19}$")
URL_RE = re.compile(r"https?://[^\s<>\"'，。！？）]+", re.IGNORECASE)
FESTIVAL_PATH_RE = re.compile(r"^/festival(?:/[A-Za-z0-9_-]{1,80})?/?$")
COVER_URL_RE = re.compile(
    r"^https://(?:i[0-2]\.hdslb\.com|archive\.biliimg\.com)/bfs/[A-Za-z0-9_./-]+$"
)
MAX_COVER_THUMB_BYTES = 98_304

CREDENTIAL_KEYS: tuple[str, ...] = ("sessdata", "bili_jct", "buvid3", "buvid4")
REFRESH_TOKEN_KEY = "refresh_token"
ALL_CREDENTIAL_KEYS: tuple[str, ...] = (*CREDENTIAL_KEYS, REFRESH_TOKEN_KEY)
COOKIE_NAMES: dict[str, str] = {
    "sessdata": "SESSDATA",
    "bili_jct": "bili_jct",
    "buvid3": "buvid3",
    "buvid4": "buvid4",
}

CANONICAL_VIDEO_HOSTS: frozenset[str] = frozenset(
    {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}
)
SHORT_LINK_HOSTS: frozenset[str] = frozenset({"b23.tv", "bili2233.cn"})
SUBTITLE_HOSTS: frozenset[str] = frozenset(
    {"aisubtitle.hdslb.com", "i0.hdslb.com", "i1.hdslb.com", "i2.hdslb.com"}
)

API_ORIGIN = "https://api.bilibili.com"
LIVE_API_ORIGIN = "https://api.live.bilibili.com"
VC_API_ORIGIN = "https://api.vc.bilibili.com"
API_ORIGINS: dict[str, str] = {
    "api": API_ORIGIN,
    "live": LIVE_API_ORIGIN,
    "vc": VC_API_ORIGIN,
}
ORIGIN_REFERERS: dict[str, tuple[str, str]] = {
    "api": ("https://www.bilibili.com/", "https://www.bilibili.com"),
    "live": ("https://live.bilibili.com/", "https://live.bilibili.com"),
    "vc": ("https://message.bilibili.com/", "https://message.bilibili.com"),
}
SPI_PATH = "/x/frontend/finger/spi"
DANMAKU_SEG_PATH = "/x/v2/dm/web/seg.so"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)
PUBLIC_USER_AGENT = USER_AGENT
ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en;q=0.8"
SEC_CH_UA = '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"'
SEC_CH_UA_MOBILE = "?0"
SEC_CH_UA_PLATFORM = '"Windows"'

GET_PATHS: frozenset[str] = frozenset(
    {
        "/x/web-interface/nav",
        "/x/web-interface/wbi/index/top/feed/rcmd",
        "/x/polymer/web-dynamic/v1/feed/all",
        "/x/web-interface/view",
        "/x/player/wbi/v2",
        "/x/v2/reply",
        "/x/v2/reply/reply",
        "/x/web-interface/archive/relation",
        "/x/v3/fav/folder/created/list-all",
        "/x/web-interface/wbi/search/type",
        "/x/web-interface/popular",
        "/x/web-interface/ranking/v2",
        "/x/v2/history/toview",
        "/x/v3/fav/resource/list",
        "/x/web-interface/history/cursor",
        "/x/web-interface/coin/today/exp",
        "/x/relation",
        "/x/msgfeed/reply",
        "/x/msgfeed/at",
        "/x/msgfeed/like",
    }
)
POST_PATHS: frozenset[str] = frozenset(
    {
        "/x/web-interface/archive/like",
        "/x/v3/fav/resource/deal",
        "/x/web-interface/coin/add",
        "/x/relation/modify",
    }
)
LIVE_AUTH_GET_PATHS: frozenset[str] = frozenset(
    {
        "/xlive/web-ucenter/user/following",
    }
)
VC_GET_PATHS: frozenset[str] = frozenset(
    {
        "/svr_sync/v1/svr_sync/fetch_session_msgs",
    }
)
VC_POST_PATHS: frozenset[str] = frozenset(
    {
        "/web_im/v1/web_im/send_msg",
    }
)
PUBLIC_READ_PATHS: frozenset[str] = frozenset(
    {
        "/x/web-interface/nav",
        "/x/web-interface/view",
        "/x/player/wbi/v2",
        "/x/v2/reply",
        "/x/v2/reply/reply",
        "/x/web-interface/wbi/search/type",
        "/x/web-interface/popular",
        "/x/web-interface/ranking/v2",
    }
)
RANKING_ALLOWED_RIDS: frozenset[int] = frozenset(
    {0, 1, 3, 4, 5, 36, 119, 129, 155, 160, 168, 181, 188, 211, 217, 223, 234}
)
RANKING_RID_NAMES: dict[int, str] = {
    0: "全站",
    1: "动画",
    3: "音乐",
    4: "游戏",
    5: "娱乐",
    36: "知识",
    119: "鬼畜",
    129: "舞蹈",
    155: "时尚",
    160: "生活",
    168: "国创",
    181: "影视",
    188: "科技",
    211: "美食",
    217: "动物圈",
    223: "汽车",
    234: "运动",
}
RANKING_NAME_TO_RID: dict[str, int] = {
    **{label: rid for rid, label in RANKING_RID_NAMES.items()},
    "综合": 0,
    "热门": 0,
    "动漫": 1,
    "动物": 217,
    "国创相关": 168,
    "数码": 188,
}

PRIVATE_SHARE_PRIORITY_SECONDS = 24 * 3600
RISK_COOLDOWN_SECONDS = 43200.0
RISK_CODES: frozenset[str] = frozenset({"bili_account_risk", "bili_cookie_expired"})
PUBLIC_DEGRADE_ERRORS: frozenset[str] = frozenset(
    {
        "bili_account_unavailable",
        "bili_account_upstream_error",
        "bili_video_schema_changed",
        "bili_video_mismatch",
        "bili_wbi_unavailable",
        "bili_subtitle_host_forbidden",
        "redirect_not_allowed",
        "upstream_body_too_large",
    }
)


# ---------------------------------------------------------------------------
# Pure text, URL, cookie, WBI & subtitle helpers
# ---------------------------------------------------------------------------


def clean_bili_text(text: Any) -> str:
    """Normalize NFKC text while stripping control characters except newline/tab."""
    return "".join(
        c
        for c in unicodedata.normalize("NFKC", str(text or ""))
        if c in "\n\t" or not unicodedata.category(c).startswith("C")
    ).strip()


def extract_url_video_ref(raw_url: str) -> tuple[str, int] | None:
    """Extract ``(bvid, page)`` from one canonical Bilibili video or festival URL."""
    if not isinstance(raw_url, str) or not raw_url:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        return None
    try:
        u = urlsplit(raw_url)
        port = u.port
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if (
        u.scheme not in {"https", "http"}
        or host not in CANONICAL_VIDEO_HOSTS
        or u.username is not None
        or u.password is not None
        or (u.scheme == "https" and port not in {None, 443})
        or (u.scheme == "http" and port not in {None, 80})
        or ".." in u.path
    ):
        return None

    qs = parse_qs(u.query, keep_blank_values=False)
    bvid: str | None = None
    match = re.fullmatch(rf"/video/({BVID})/?", u.path)
    if match:
        bvid = match[1]
    elif FESTIVAL_PATH_RE.fullmatch(u.path):
        raw_bvids = qs.get("bvid")
        if raw_bvids and BVID_RE.fullmatch(raw_bvids[0]):
            bvid = raw_bvids[0]
    if not bvid:
        return None

    page = 1
    raw_pages = qs.get("p")
    if raw_pages:
        raw_p = raw_pages[0].strip()
        if re.fullmatch(r"[1-9][0-9]{0,2}", raw_p):
            parsed_page = int(raw_p)
            if 1 <= parsed_page <= 999:
                page = parsed_page
    return bvid, page


def extract_url_bvid(raw_url: str) -> str | None:
    """Extract a canonical BV ID from one Bilibili video or festival URL."""
    ref = extract_url_video_ref(raw_url)
    return ref[0] if ref is not None else None


def extract_video_ref(text: str) -> tuple[str, int] | None:
    """Extract ``(bvid, page)`` from canonical Bilibili URLs or bare BV text."""
    if not isinstance(text, str) or not text:
        return None
    for raw in URL_RE.findall(text):
        ref = extract_url_video_ref(raw)
        if ref is not None:
            return ref
    bare = BV_RE.findall(URL_RE.sub(" ", text))
    if bare:
        return bare[0], 1
    return None


def extract_bvid(text: str) -> str | None:
    """Extract a canonical Bilibili BV ID from canonical Bilibili URLs or bare text."""
    ref = extract_video_ref(text)
    return ref[0] if ref is not None else None


def validate_short_link(url: str) -> str | None:
    """Validate strict HTTPS short links (``b23.tv``, ``bili2233.cn``) and return host."""
    if not isinstance(url, str) or not url:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return None
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if (
        u.scheme != "https"
        or host not in SHORT_LINK_HOSTS
        or u.username is not None
        or u.password is not None
        or port not in {None, 443}
        or u.query
        or u.fragment
        or not re.fullmatch(r"/[A-Za-z0-9]{1,32}", u.path)
    ):
        return None
    return host


def validate_subtitle_url(url: str, *, error_cls: type[Exception] = ValueError) -> str:
    """Validate an HTTPS Bilibili subtitle URL against the strict host/path allowlist."""
    if (
        not isinstance(url, str)
        or len(url) > 2048
        or any(ord(c) < 32 or ord(c) == 127 for c in url)
    ):
        raise error_cls("bili_subtitle_host_forbidden")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise error_cls("bili_subtitle_host_forbidden") from None
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host not in SUBTITLE_HOSTS
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or not parsed.path.startswith("/bfs/")
        or ".." in parsed.path.split("/")
    ):
        raise error_cls("bili_subtitle_host_forbidden")
    return url


def validate_cookie(value: Any) -> str:
    """Reject raw Cookie headers, whitespace, or control bytes."""
    if (
        not isinstance(value, str)
        or len(value) > 4096
        or any(ord(c) < 33 or ord(c) > 126 or c in ";\r\n" for c in value)
    ):
        raise ValueError("Paste only the cookie value, not the complete Cookie header")
    return value


def has_voucher(value: Any) -> bool:
    """Recursively detect Bilibili ``v_voucher`` risk-challenge payloads."""
    if isinstance(value, dict):
        return bool(value.get("v_voucher")) or any(has_voucher(v) for v in value.values())
    if isinstance(value, list):
        return any(has_voucher(v) for v in value)
    return False


def video_duration(value: Any) -> float | None:
    """Return finite positive video duration in seconds, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) and value > 0 else None
    except OverflowError:
        return None


def subtitle_timestamp(value: Any) -> float | None:
    """Return finite non-negative subtitle timestamp in seconds, or None."""
    if value == 0 and not isinstance(value, bool):
        return 0.0
    return video_duration(value)


def subtitle_text(body: Any, duration: float | None) -> tuple[str, bool, str]:
    """Bound subtitle text without describing clipped or untimed transcripts as complete."""
    lines = body.get("body") if isinstance(body, dict) else None
    if not isinstance(lines, list) or not lines:
        return "", False, "unavailable"
    parts: list[str] = []
    starts: list[float] = []
    ends: list[float] = []
    valid = True
    for line in lines[:1000]:
        if not isinstance(line, dict) or not isinstance(line.get("content"), str):
            valid = False
            continue
        text = clean_bili_text(line["content"])
        if text:
            parts.append(text)
        start, end = subtitle_timestamp(line.get("from")), subtitle_timestamp(line.get("to"))
        if (
            start is None
            or end is None
            or end <= start
            or (duration is not None and end > duration + 5)
        ):
            valid = False
        else:
            starts.append(start)
            ends.append(end)
    joined = " ".join(parts)
    clipped = len(lines) > 1000 or len(joined) > 12000
    joined = joined[:12000]
    if not joined:
        return "", False, "unavailable"
    complete = bool(
        not clipped
        and valid
        and duration is not None
        and ends
        and min(starts) <= max(5, duration * 0.05)
        and max(ends) >= min(duration - 5, duration * 0.95)
    )
    status = "truncated" if clipped else "complete" if complete else "partial"
    return joined, complete, status


def resolve_ranking_rid(value: Any) -> int | None:
    """Resolve an integer rid or Chinese partition label against ``RANKING_ALLOWED_RIDS``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value in RANKING_ALLOWED_RIDS else None
    text = clean_bili_text(value)
    if not text:
        return None
    if text.isdigit():
        num = int(text)
        return num if num in RANKING_ALLOWED_RIDS else None
    return RANKING_NAME_TO_RID.get(text)


# ---------------------------------------------------------------------------
# Strict Pydantic policy, credential & selection models
# ---------------------------------------------------------------------------


class BiliPolicy(BaseModel):
    """Strict autonomous Bilibili patrol and interaction policy."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    enabled: bool = False
    allow_like: bool = False
    allow_favorite: bool = False
    favorite_folder_id: str = Field(default="", pattern=r"^[1-9][0-9]{0,19}$|^$")
    daily_action_limit: int = Field(default=1, ge=1, le=2)

    # Tier 1 perception (read-only)
    enable_danmaku: bool = True
    enable_sub_replies: bool = True
    allow_search: bool = True
    enable_rich_dynamics: bool = True

    # Tier 2 coin & follow (default OFF)
    allow_coin: bool = False
    daily_coin_limit: int = Field(default=1, ge=1, le=2)
    coin_multiply: int = Field(default=1, ge=1, le=2)
    min_coin_balance_reserve: int = Field(default=10, ge=0, le=500)
    allow_follow: bool = False
    daily_follow_limit: int = Field(default=1, ge=1, le=1)
    max_auto_follow_total: int = Field(default=20, ge=1, le=50)

    # Tier 2 Owner DM & Inbox (default OFF)
    owner_bili_uid: str = Field(default="", pattern=r"^[1-9][0-9]{0,19}$|^$")
    enable_owner_dm_watch: bool = False
    allow_owner_dm_reply: bool = False
    enable_inbox_digest: bool = False

    # Tier 3 Dynamic Drafts (default OFF)
    allow_dynamic_draft: bool = False
    daily_draft_limit: int = Field(default=2, ge=1, le=5)

    @model_validator(mode="after")
    def folder_required(self) -> BiliPolicy:
        if self.allow_favorite and not self.favorite_folder_id:
            raise ValueError("An explicit owned favorite folder is required")
        if self.enable_owner_dm_watch and not self.owner_bili_uid:
            raise ValueError("owner_bili_uid is required when enable_owner_dm_watch is enabled")
        if self.allow_owner_dm_reply and (
            not self.enable_owner_dm_watch or not self.owner_bili_uid
        ):
            raise ValueError(
                "allow_owner_dm_reply requires enable_owner_dm_watch and non-empty owner_bili_uid"
            )
        return self


class CredentialUpdate(BaseModel):
    """Strict credential update payload with cookie-header rejection."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    sessdata: str = ""
    bili_jct: str = ""
    buvid3: str = ""
    buvid4: str = ""
    refresh_token: str = ""
    clear: bool = False
    clear_cooldown: bool = False

    @field_validator(*ALL_CREDENTIAL_KEYS)
    @classmethod
    def valid(cls, value: str) -> str:
        return validate_cookie(value)


class Pick(BaseModel):
    """Single selected patrol candidate."""

    model_config = ConfigDict(extra="forbid", strict=True)

    bvid: str = Field(pattern="^" + BVID + "$")
    like: bool = False
    favorite: bool = False
    coin: bool = False
    follow_up: bool = False
    share_owner: bool = False
    private_topic_ref: str = Field(default="", max_length=48)


class Selection(BaseModel):
    """Model candidate selection output."""

    model_config = ConfigDict(extra="forbid", strict=True)

    selected: list[Pick] = Field(max_length=2)
    mood_longnick: str = Field(default="", max_length=80)


__all__ = [
    "ACCEPT_LANGUAGE",
    "ALL_CREDENTIAL_KEYS",
    "API_ORIGIN",
    "API_ORIGINS",
    "BVID",
    "BVID_RE",
    "BV_RE",
    "CANONICAL_VIDEO_HOSTS",
    "COOKIE_NAMES",
    "COVER_URL_RE",
    "CREDENTIAL_KEYS",
    "DANMAKU_SEG_PATH",
    "FESTIVAL_PATH_RE",
    "GET_PATHS",
    "LIVE_API_ORIGIN",
    "LIVE_AUTH_GET_PATHS",
    "MAX_COVER_THUMB_BYTES",
    "MID_RE",
    "MIXIN_KEY_ENC_TAB",
    "ORIGIN_REFERERS",
    "POST_PATHS",
    "PRIVATE_SHARE_PRIORITY_SECONDS",
    "PUBLIC_DEGRADE_ERRORS",
    "PUBLIC_READ_PATHS",
    "PUBLIC_USER_AGENT",
    "RANKING_ALLOWED_RIDS",
    "RANKING_NAME_TO_RID",
    "RANKING_RID_NAMES",
    "REFRESH_TOKEN_KEY",
    "RISK_CODES",
    "RISK_COOLDOWN_SECONDS",
    "SEC_CH_UA",
    "SEC_CH_UA_MOBILE",
    "SEC_CH_UA_PLATFORM",
    "SHORT_LINK_HOSTS",
    "SPI_PATH",
    "SUBTITLE_HOSTS",
    "URL_RE",
    "USER_AGENT",
    "VC_API_ORIGIN",
    "VC_GET_PATHS",
    "VC_POST_PATHS",
    "BiliPolicy",
    "CredentialUpdate",
    "Pick",
    "Selection",
    "clean_bili_text",
    "derive_mixin_key",
    "extract_bvid",
    "extract_url_bvid",
    "extract_url_video_ref",
    "extract_video_ref",
    "extract_wbi_keys",
    "filter_wbi_value",
    "has_voucher",
    "resolve_ranking_rid",
    "subtitle_text",
    "subtitle_timestamp",
    "validate_cookie",
    "validate_short_link",
    "validate_subtitle_url",
    "video_duration",
    "wbi_keys",
    "wbi_sign",
]
