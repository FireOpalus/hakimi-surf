"""Zero-dependency canonical Bilibili WBI key extraction and query-signing helpers.

Single source of truth imported by:
- ``hakimi_plugin_sdk.bili_common`` (re-exported for kernel & plugin consumers)
- ``plugins/bilibili/patrol.py`` (patrol plugin)
- ``hakimi.modules.platforms.bilibili.bili_watcher`` (built-in Bilibili module)
- ``plugins/song_finder/provider_bilibili.py`` (anonymous public song fetcher)

Must remain 100% stdlib-only (zero third-party libraries and zero ``hakimi.*`` imports)
so it works inside minimal plugin containers (including ``plugins/doc_render`` without
``httpx``) and isolated subprocess workers.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

MIXIN_KEY_ENC_TAB: tuple[int, ...] = (
    46,
    47,
    18,
    2,
    53,
    8,
    23,
    32,
    15,
    50,
    10,
    31,
    58,
    3,
    45,
    35,
    27,
    43,
    5,
    49,
    33,
    9,
    42,
    19,
    29,
    28,
    14,
    39,
    12,
    38,
    41,
    13,
    37,
    48,
    7,
    16,
    24,
    55,
    40,
    61,
    26,
    17,
    0,
    1,
    60,
    51,
    30,
    4,
    22,
    25,
    54,
    21,
    56,
    59,
    6,
    63,
    57,
    62,
    11,
    36,
    20,
    34,
    44,
    52,
)

_WBI_KEY_HEX_RE = re.compile(r"[a-fA-F0-9]{32}")
_WBI_KEY_PAIR_HEX_RE = re.compile(r"[a-fA-F0-9]{64}")
_WBI_VALUE_STRIP_RE = re.compile(r"[!'()*]")


def derive_mixin_key(
    keys: tuple[str, str] | list[str] | None,
    *,
    error_cls: type[Exception] = ValueError,
    error_code: str = "bili_wbi_unavailable",
) -> str:
    """Derive the 32-char WBI mixin key from a validated ``(img_key, sub_key)`` pair."""
    if not keys or not all(isinstance(k, str) for k in keys):
        raise error_cls(error_code)
    raw = "".join(keys)
    if not _WBI_KEY_PAIR_HEX_RE.fullmatch(raw):
        raise error_cls(error_code)
    return "".join(raw[index] for index in MIXIN_KEY_ENC_TAB)[:32]


def filter_wbi_value(value: Any) -> str:
    """Strip WBI-disallowed punctuation characters from a query parameter value."""
    return _WBI_VALUE_STRIP_RE.sub("", str(value))


def wbi_keys(
    data: Any,
    *,
    require_https: bool = False,
    error_cls: type[Exception] = ValueError,
    error_code: str = "bili_wbi_unavailable",
) -> tuple[str, str]:
    """Extract 32-hex WBI image/sub keys from ``/x/web-interface/nav`` response data."""
    wbi_img = data.get("wbi_img") if isinstance(data, dict) else None
    if not isinstance(wbi_img, dict):
        raise error_cls(error_code)
    keys: list[str] = []
    for name in ("img_url", "sub_url"):
        url = str(wbi_img.get(name, "") or "")
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise error_cls(error_code) from None
        if require_https and parsed.scheme != "https":
            raise error_cls(error_code)
        key = parsed.path.rsplit("/", 1)[-1].split(".")[0]
        if not _WBI_KEY_HEX_RE.fullmatch(key):
            raise error_cls(error_code)
        keys.append(key)
    return (keys[0], keys[1])


extract_wbi_keys = wbi_keys


def wbi_sign(
    params: Mapping[str, Any],
    keys: tuple[str, str] | list[str] | None,
    now: float,
    *,
    error_cls: type[Exception] = ValueError,
    error_code: str = "bili_wbi_unavailable",
) -> dict[str, str]:
    """Sign Bilibili WBI query parameters using current ``img_key`` + ``sub_key``."""
    mixin = derive_mixin_key(keys, error_cls=error_cls, error_code=error_code)
    values: dict[str, Any] = {**params, "wts": str(int(now))}
    cleaned: dict[str, str] = {k: filter_wbi_value(v) for k, v in sorted(values.items())}
    cleaned["w_rid"] = hashlib.md5(
        (urlencode(cleaned, quote_via=quote) + mixin).encode("utf-8")
    ).hexdigest()
    return cleaned


def bind_wbi_helpers(
    error_cls: type[Exception],
) -> tuple[
    Callable[[Any], tuple[str, str]],
    Callable[[Mapping[str, Any], tuple[str, str] | list[str] | None, float], dict[str, str]],
]:
    """Return ``(wbi_keys, wbi_sign)`` wrappers bound to ``error_cls`` with ``__wrapped__``."""

    def _bound_wbi_keys(data: Any) -> tuple[str, str]:
        """Extract 32-hex WBI image/sub keys from ``/x/web-interface/nav`` response data."""
        return wbi_keys(data, error_cls=error_cls)

    def _bound_wbi_sign(
        params: Mapping[str, Any],
        keys: tuple[str, str] | list[str] | None,
        now: float,
    ) -> dict[str, str]:
        """Sign Bilibili WBI query parameters using current ``img_key`` + ``sub_key``."""
        return wbi_sign(params, keys, now, error_cls=error_cls)

    _bound_wbi_keys.__name__ = "wbi_keys"
    _bound_wbi_keys.__wrapped__ = wbi_keys  # type: ignore[attr-defined]
    _bound_wbi_sign.__name__ = "wbi_sign"
    _bound_wbi_sign.__wrapped__ = wbi_sign  # type: ignore[attr-defined]
    return _bound_wbi_keys, _bound_wbi_sign


__all__ = [
    "MIXIN_KEY_ENC_TAB",
    "bind_wbi_helpers",
    "derive_mixin_key",
    "extract_wbi_keys",
    "filter_wbi_value",
    "wbi_keys",
    "wbi_sign",
]
