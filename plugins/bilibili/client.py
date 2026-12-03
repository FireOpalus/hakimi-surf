"""Standalone anonymous read-only public Bilibili metadata client."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from hakimi_plugin_sdk import PluginRpcError
from hakimi_plugin_sdk.bili_common import (
    API_ORIGIN,
    BV_RE,
    BVID,
    BVID_RE,
    CANONICAL_VIDEO_HOSTS,
    FESTIVAL_PATH_RE,
    LIVE_API_ORIGIN,
    MID_RE,
    SHORT_LINK_HOSTS,
    URL_RE,
    clean_bili_text,
    extract_bvid,
    extract_url_bvid,
    extract_url_video_ref,
    extract_video_ref,
    validate_short_link,
)
from hakimi_plugin_sdk.bili_http import (
    CIRCUIT_BREAK_SECONDS,
    LIVE_API_PATHS,
    PLUGIN_NODE_TRANSPORT_ERRORS,
    PUBLIC_API_PATHS,
    PUBLIC_DEFAULT_HEADERS,
    SPACE_FEED_PATH,
    VIEW_PATH,
    BiliPublicProtocolMixin,
    PublicVideo,
    extract_video_tags,
    optional_non_negative_int,
    parse_public_video,
    parse_space_updates,
)
from hakimi_plugin_sdk.http_utils import bounded_json as _sdk_bounded_json

log = logging.getLogger("hakimi_plugin_bilibili")

_BVID_FULL_RE = BVID_RE
_FESTIVAL_PATH_RE = FESTIVAL_PATH_RE
NODE_TRANSPORT_ERRORS = PLUGIN_NODE_TRANSPORT_ERRORS
_DEFAULT_HEADERS = PUBLIC_DEFAULT_HEADERS


class BiliClientError(PluginRpcError):
    """Constant-code Bilibili client failure compatible with PluginRpcError."""

    def __init__(self, code: str, detail: str = "", message: str = "") -> None:
        super().__init__(code, message)
        self.detail = detail


clean_text = clean_bili_text
_extract_url_video_ref = extract_url_video_ref
_extract_url_bvid = extract_url_bvid
_is_valid_short_link = validate_short_link
_optional_non_negative_int = optional_non_negative_int
_extract_tags = extract_video_tags


async def bounded_json(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int = 1_048_576,
    **kwargs: Any,
) -> dict[str, Any]:
    """Stream one JSON object response up to `max_bytes` without following redirects."""
    return await _sdk_bounded_json(
        http,
        method,
        url,
        max_bytes=max_bytes,
        error_cls=BiliClientError,
        **kwargs,
    )


__all__ = [
    "API_ORIGIN",
    "BVID",
    "BVID_RE",
    "BV_RE",
    "CANONICAL_VIDEO_HOSTS",
    "CIRCUIT_BREAK_SECONDS",
    "LIVE_API_ORIGIN",
    "LIVE_API_PATHS",
    "MID_RE",
    "NODE_TRANSPORT_ERRORS",
    "PUBLIC_API_PATHS",
    "SHORT_LINK_HOSTS",
    "URL_RE",
    "BiliClientError",
    "BiliPublicClient",
    "PublicVideo",
    "bounded_json",
    "clean_text",
    "extract_bvid",
    "extract_video_ref",
]


class BiliPublicClient(BiliPublicProtocolMixin):
    """Anonymous, read-only public Bilibili metadata client with CN node delegation."""

    _error_cls = BiliClientError
    _rpc_error_types = (PluginRpcError, TimeoutError, OSError)
    _transport_errors = NODE_TRANSPORT_ERRORS

    def __init__(
        self,
        plugin_client: Any = None,
        http_client: httpx.AsyncClient | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        env_defaults: dict[str, Any] | None = None,
    ) -> None:
        self.plugin_client = plugin_client
        self._owns_http = http_client is None
        self.http = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(timeout=15.0, trust_env=False, follow_redirects=False)
        )
        self.clock = clock
        self.sleep = sleep
        self.module_enabled: Callable[[], bool] | bool = True
        self.node_connected: bool = False

        self.bilibili_enabled: bool = True
        self.bilibili_min_interval_seconds: float = 3.0
        self.node_bili_delegate_enabled: bool = True
        self.node_bili_fallback_local: bool = True
        if env_defaults is not None:
            self.apply_env_defaults(env_defaults)

        self.lock = asyncio.Lock()
        self.last_request: float = 0.0
        self._has_requested: bool = False
        self.blocked_until: float = 0.0
        self.cache: dict[str, tuple[float, dict[str, Any]]] = {}

    async def close(self) -> None:
        if self._owns_http:
            await self.http.aclose()

    def apply_env_defaults(self, defaults: dict[str, Any] | None) -> None:
        """Apply configuration defaults returned from kernel `env_defaults`."""
        if not isinstance(defaults, dict):
            return
        if "bilibili_enabled" in defaults:
            self.set_enabled(bool(defaults["bilibili_enabled"]))
        if "bilibili_min_interval_seconds" in defaults:
            self.set_min_interval(defaults["bilibili_min_interval_seconds"])
        if "node_bili_delegate_enabled" in defaults:
            self.set_delegate_enabled(bool(defaults["node_bili_delegate_enabled"]))
        if "node_bili_fallback_local" in defaults:
            self.set_fallback_local(bool(defaults["node_bili_fallback_local"]))

    def set_enabled(self, enabled: bool) -> None:
        self.bilibili_enabled = bool(enabled)

    def set_min_interval(self, seconds: float) -> None:
        val = float(seconds)
        if not math.isfinite(val) or val < 0.0:
            raise ValueError("bilibili_min_interval_seconds must be non-negative and finite")
        self.bilibili_min_interval_seconds = min(val, 30.0)

    def set_delegate_enabled(self, enabled: bool) -> None:
        self.node_bili_delegate_enabled = bool(enabled)

    def set_fallback_local(self, enabled: bool) -> None:
        self.node_bili_fallback_local = bool(enabled)

    def set_node_connected(self, connected: bool) -> None:
        self.node_connected = bool(connected)

    def set_module_enabled(self, enabled: bool) -> None:
        self.module_enabled = bool(enabled)

    def _public_clock(self) -> float:
        return self.clock()

    def _public_logger(self) -> logging.Logger:
        return log

    def _public_allowed_paths(self, *, live: bool) -> frozenset[str]:
        return LIVE_API_PATHS if live else PUBLIC_API_PATHS

    def _public_short_headers(self) -> dict[str, str]:
        return {
            "User-Agent": _DEFAULT_HEADERS["User-Agent"],
            "Accept-Language": _DEFAULT_HEADERS["Accept-Language"],
            "Sec-Ch-Ua": _DEFAULT_HEADERS["Sec-Ch-Ua"],
            "Sec-Ch-Ua-Mobile": _DEFAULT_HEADERS["Sec-Ch-Ua-Mobile"],
            "Sec-Ch-Ua-Platform": _DEFAULT_HEADERS["Sec-Ch-Ua-Platform"],
        }

    def _is_module_enabled(self) -> bool:
        return (
            bool(self.module_enabled())
            if callable(self.module_enabled)
            else bool(self.module_enabled)
        )

    def _is_bilibili_enabled(self) -> bool:
        return self.bilibili_enabled

    def _can_delegate(self) -> bool:
        return bool(
            self.plugin_client is not None
            and self.node_connected
            and self.node_bili_delegate_enabled
        )

    def _fallback_local(self) -> bool:
        return self.node_bili_fallback_local

    async def _node_call(self, action: str, params: dict[str, Any]) -> Any:
        return await self.plugin_client.node_call(action, params)

    async def _fetch_json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        return await bounded_json(self.http, method, url, **kwargs)

    async def _pace_locked(self) -> None:
        now = self.clock()
        if self._has_requested or self.last_request > 0.0:
            delay = self.bilibili_min_interval_seconds - (now - self.last_request)
            if delay > 0:
                await self.sleep(delay)
        if not self._is_module_enabled():
            raise BiliClientError("module_disabled")
        self.last_request = self.clock()
        self._has_requested = True

    def _extract_error(self, exc: BaseException) -> tuple[str, str]:
        if isinstance(exc, PluginRpcError):
            return exc.code, getattr(exc, "detail", "") or exc.message
        return str(exc) or type(exc).__name__, ""

    _extract_error_code = _extract_error

    async def resolve_short(self, url: str) -> str | None:
        """Resolve only a strict HTTPS short link header without following redirects."""
        if not self._is_module_enabled():
            raise BiliClientError("module_disabled")
        if not self.bilibili_enabled:
            raise BiliClientError("bilibili_disabled")
        host = _is_valid_short_link(url)
        if host is None:
            raise BiliClientError("invalid_bilibili_short_link")
        return await self._resolve_short_locked(
            url, allow_delegate=host == "b23.tv" and self._can_delegate()
        )

    async def video(self, bvid: str) -> dict[str, Any]:
        """Fetch and normalize public metadata for one Bilibili video."""
        if not isinstance(bvid, str) or not BVID_RE.fullmatch(bvid):
            raise BiliClientError("invalid_bvid")
        data = await self._get(VIEW_PATH, {"bvid": bvid}, bvid, 600)
        return parse_public_video(bvid, data, error_cls=BiliClientError)

    async def updates(self, mid: str) -> list[dict[str, Any]]:
        """Fetch recent archive uploads for a creator MID."""
        if not isinstance(mid, str) or not MID_RE.fullmatch(mid):
            raise BiliClientError("invalid_mid")
        data = await self._get(SPACE_FEED_PATH, {"host_mid": mid}, "up:" + mid, 600)
        return parse_space_updates(mid, data, error_cls=BiliClientError)
