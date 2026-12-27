"""Shared constants, pure helpers, and facade-lookup utilities for `hakimi.bili_bridge`."""

from __future__ import annotations

import logging
import math
import sys
from typing import Any

from pydantic import ValidationError

from hakimi_plugin_sdk.bili_common import (
    MID_RE,
    PUBLIC_DEGRADE_ERRORS,
    RISK_CODES,
    BiliPolicy,
    validate_cookie,
)

from .models import Video
from .security import Rejected, clean_text

log = logging.getLogger("hakimi")

_BILI_PRIVATE_SHARE_PRIORITY_SECONDS = 24 * 3600
_BILI_PRIVATE_HANDLE_TTL_SECONDS = 1800.0
_BILI_PRIVATE_HANDLE_MAX_COMMITS = 2
_MAX_BILI_PRIVATE_HANDLES = 64

_RISK_CODES = RISK_CODES
_RPC_TRANSPORT_ERRORS = frozenset({"plugin_disconnected", "plugin_rpc_timeout"})
_PUBLIC_DEGRADE_ERRORS = (
    PUBLIC_DEGRADE_ERRORS | _RPC_TRANSPORT_ERRORS | frozenset({"bilibili_unavailable"})
)
_REVOCATION_ERRORS = frozenset(
    {
        "module_disabled",
        "bili_settings_changed",
        "bili_request_revoked",
        "video_watch_invalidated",
    }
)
_validate_cookie_str = validate_cookie
BILI_BROWSE_KINDS = frozenset({"toview", "favorites", "history", "live_following", "rich_dynamics"})
BILI_SEARCH_TYPES = frozenset({"video", "bili_user"})
_MAX_OWNER_DM_SEEN = 256
_OWNER_DM_SEEN_TTL_SECONDS = 3600.0


def _facade_attr(name: str, default: Any) -> Any:
    """Resolve `name` from `hakimi.bili_bridge` when loaded so facade monkeypatches take effect."""
    mod = sys.modules.get("hakimi.bili_bridge")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


def _secret_str(raw: Any) -> str:
    return raw.get_secret_value() if hasattr(raw, "get_secret_value") else str(raw or "")


def _to_video(raw: Any, *, expected_bvid: str | None = None) -> Video:
    if not isinstance(raw, dict):
        raise Rejected("bilibili_schema_changed")
    try:
        bv = str(raw["bvid"])
        if expected_bvid is not None and bv != expected_bvid:
            raise ValueError("bvid_mismatch")
        raw_pub = raw.get("published_at", 0)
        if isinstance(raw_pub, bool):
            raise ValueError("invalid_published_at")
        return Video(
            bvid=bv,
            mid=str(raw["mid"]),
            title=clean_text(str(raw["title"]))[:200],
            description=clean_text(str(raw.get("description", "")))[:2000],
            author=clean_text(str(raw["author"]))[:100],
            published_at=int(raw_pub),
        )
    except (KeyError, TypeError, ValueError, ValidationError):
        raise Rejected("bilibili_schema_changed") from None


def _env_policy_dict(settings: Any) -> dict[str, Any]:
    return BiliPolicy(
        enabled=bool(getattr(settings, "bili_autonomous_enabled", False))
    ).model_dump()


def _clean_policy_dict(raw: dict[str, Any], env_policy: dict[str, Any]) -> dict[str, Any]:
    merged = dict(env_policy)
    if isinstance(raw, dict):
        for key in BiliPolicy.model_fields:
            if key in raw:
                merged[key] = raw[key]
    try:
        return BiliPolicy.model_validate(merged).model_dump()
    except ValidationError:
        return BiliPolicy.model_validate(env_policy).model_dump()


def _normalize_follow_items(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw[:200]:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("mid") or "").strip()
        if not MID_RE.fullmatch(mid):
            continue
        ts = _finite_float(entry.get("followed_at"))
        out.append(
            {
                "mid": mid,
                "uname": clean_text(str(entry.get("uname") or ""))[:80],
                "reason": clean_text(str(entry.get("reason") or ""))[:160],
                "source_bvid": str(entry.get("source_bvid") or "")[:32],
                "followed_at": ts if ts is not None else 0.0,
                "status": str(entry.get("status") or "followed")[:32],
            }
        )
    return out


def _is_active_follow(entry: dict[str, Any]) -> bool:
    return str(entry.get("status") or "followed") != "unfollowed"


def _coin_balance_from_account(account_state: dict[str, Any]) -> float | int | None:
    raw_bal = account_state.get("coin_balance")
    if raw_bal is None and isinstance(account_state.get("account"), dict):
        acc = account_state["account"]
        raw_bal = acc.get("coin_balance")
        if raw_bal is None:
            raw_bal = acc.get("money")
    if isinstance(raw_bal, bool) or raw_bal is None:
        return None
    if isinstance(raw_bal, int):
        return raw_bal
    if isinstance(raw_bal, float) and math.isfinite(raw_bal):
        return raw_bal
    return None


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        fval = float(value)
    except OverflowError:
        return None
    return fval if math.isfinite(fval) else None


def _private_priority_visible(
    meta: dict[str, Any] | None, *, session_scope: str, now: float
) -> tuple[bool, bool]:
    if not isinstance(meta, dict):
        return True, False
    p_scope = str(meta.get("private_scope") or "")
    exp = _finite_float(meta.get("private_expires_at")) or 0.0
    if p_scope and exp > now:
        if session_scope and session_scope == p_scope:
            return True, True
        return False, False
    return True, False


def _extract_frame_body(frame: dict[str, Any], primary_key: str) -> dict[str, Any]:
    if primary_key in frame:
        return frame
    nested = frame.get("payload")
    if isinstance(nested, dict):
        return nested
    return frame
