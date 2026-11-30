"""Shared bounded media HTTP fetch, SSRF DNS pinning, TLS-SNI client, and LRU cache primitives.

Consolidates the common networking, SSRF public-IP pinning, base64 RPC payload bounds,
sanitized warning logs, scoped in-memory LRU fetch cache, and bounded local disk LRU
cache used across image and audio media pipelines.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import re
import socket
import ssl
import tempfile
from collections import OrderedDict
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import aiohttp
from aiohttp.abc import AbstractResolver

from .config import Settings
from .net_safety import REDIRECT_STATUSES, UnsafeNetworkError, resolve_public_aiohttp_hosts
from .security import Rejected

BROWSER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
DEFAULT_CHUNK_SIZE = 65536
DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_FETCH_LOCK_STRIPES = 64
_SAFE_DISK_CACHE_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

log = logging.getLogger("hakimi")


class MediaHTTPFailure(Rejected):
    """HTTP status failure carrying only constant error code and numeric status."""

    def __init__(self, code: str, status: int) -> None:
        super().__init__(code)
        self.status = status


class PublicResolver(AbstractResolver):
    """aiohttp DNS resolver that pins connect-time addresses to validated global public IPs."""

    def __init__(
        self,
        *,
        dns_error_code: str = "image_dns_failed",
        address_error_code: str = "image_address_forbidden",
    ) -> None:
        self._dns_error_code = dns_error_code
        self._address_error_code = address_error_code

    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_INET
    ) -> list[dict[str, Any]]:
        try:
            return await resolve_public_aiohttp_hosts(host, port, family=family)
        except UnsafeNetworkError as exc:
            if exc.code == "dns_failed":
                raise Rejected(self._dns_error_code) from None
            raise Rejected(self._address_error_code) from None

    async def close(self) -> None:
        pass


def build_legacy_cdn_ssl_context() -> ssl.SSLContext:
    """Return compatibility TLS context strictly scoped to legacy QQ CDN image downloads."""
    legacy_tls = ssl.create_default_context()
    legacy_tls.check_hostname = False
    legacy_tls.verify_mode = ssl.CERT_NONE
    legacy_tls.set_ciphers("DEFAULT:@SECLEVEL=1")
    return legacy_tls


def create_pinned_media_session(
    *,
    total_timeout: float,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    limit: int = 2,
    legacy_tls: bool = False,
    resolver: AbstractResolver | None = None,
) -> aiohttp.ClientSession:
    """Create an aiohttp session pinning DNS to public IPs while preserving TLS SNI."""
    # Keep DNS pinning in aiohttp: httpx's high-level API cannot pin validated DNS
    # results while preserving TLS SNI. Compatibility TLS is opt-in and restricted
    # exclusively to QQ image CDN clients.
    connector_kwargs: dict[str, Any] = {
        "resolver": resolver or PublicResolver(),
        "use_dns_cache": False,
        "limit": limit,
    }
    if legacy_tls:
        connector_kwargs["ssl"] = build_legacy_cdn_ssl_context()
    connector = aiohttp.TCPConnector(**connector_kwargs)
    return aiohttp.ClientSession(
        connector=connector,
        trust_env=False,
        cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False,
        timeout=aiohttp.ClientTimeout(total=total_timeout, connect=connect_timeout),
    )


def warn_media_download_failed(event_name: str, stage: str, exc: BaseException) -> None:
    """Log sanitized media failure diagnostics without URLs, file IDs, or payloads."""
    status = getattr(exc, "status", None)
    log.warning(
        "event=%s stage=%s exception=%s status=%s",
        event_name,
        stage,
        type(exc).__name__,
        status if isinstance(status, int) else "none",
    )


def check_declared_byte_size(declared: Any, *, max_bytes: int, too_large_code: str) -> None:
    """Reject untrusted RPC responses whose declared file size exceeds ``max_bytes``."""
    if (
        declared is not None
        and not isinstance(declared, bool)
        and str(declared).isdecimal()
        and int(declared) > max_bytes
    ):
        raise Rejected(too_large_code)


def decode_bounded_base64_payload(raw: str, *, max_bytes: int, too_large_code: str) -> bytes:
    """Validate base64 length bounds and strictly decode an inline RPC media payload."""
    cleaned = raw[9:] if raw.startswith("base64://") else raw
    if len(cleaned) > 4 * ((max_bytes + 2) // 3):
        raise Rejected(too_large_code)
    decoded = base64.b64decode(cleaned, validate=True)
    if not decoded or len(decoded) > max_bytes:
        raise Rejected(too_large_code)
    return decoded


async def fetch_bounded_http_media(
    client: aiohttp.ClientSession,
    url: str,
    *,
    url_validator: Callable[[str], str],
    max_bytes: int,
    timeout_seconds: float,
    accept: str,
    http_error_factory: Callable[[int], Exception],
    download_failed_code: str,
    too_large_code: str,
    allowed_content_types: Collection[str] | None = None,
    rejected_content_types: Collection[str] | None = None,
    max_redirects: int = 0,
    require_non_empty: bool = False,
    user_agent: str = BROWSER_AGENT,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> bytes:
    """Stream-download bounded media bytes with per-hop URL validation and size enforcement."""
    current = url
    hops = max(1, int(max_redirects) + 1)
    async with asyncio.timeout(timeout_seconds):
        for _ in range(hops):
            checked = url_validator(current)
            async with client.get(
                checked,
                allow_redirects=False,
                headers={"Accept": accept, "User-Agent": user_agent},
            ) as response:
                if max_redirects > 0 and response.status in REDIRECT_STATUSES:
                    loc = response.headers.get("Location", "").strip()
                    if not loc:
                        raise http_error_factory(response.status)
                    current = urljoin(checked, loc)
                    continue
                if response.status != 200:
                    raise http_error_factory(response.status)
                content_type = (response.content_type or "").lower()
                if (
                    response.headers.get("Content-Encoding", "identity") != "identity"
                    or (response.content_length or 0) > max_bytes
                    or (
                        allowed_content_types is not None
                        and response.content_type not in allowed_content_types
                    )
                    or (
                        rejected_content_types is not None
                        and content_type in rejected_content_types
                    )
                ):
                    raise Rejected(download_failed_code)
                raw = bytearray()
                async for chunk in response.content.iter_chunked(chunk_size):
                    raw.extend(chunk)
                    if len(raw) > max_bytes:
                        raise Rejected(too_large_code)
                if require_non_empty and not raw:
                    raise Rejected(download_failed_code)
                return bytes(raw)
    raise Rejected(download_failed_code)


class MediaFetchBase:
    """Shared base for bounded media loaders (pinned HTTP client, plugin media, LRU cache)."""

    _media_kind: str = "media"
    _warn_event: str = "media_download_failed"
    _http_timeout: float = 15.0
    _legacy_tls: bool = False
    _cache_limit_bytes: int = 32 * 1024 * 1024
    _cache_max_entries: int = 512
    _cache_max_aliases: int = 2048
    _cache_per_scope_limit: int = 30
    _decode_concurrency: int = 1
    _download_concurrency: int = 2

    def __init__(
        self,
        settings: Settings,
        transport: Any = None,
        *,
        plugin_bus: Any = None,
    ) -> None:
        self.s, self.transport = settings, transport
        self.plugin_bus = plugin_bus
        self.decode_slots = asyncio.Semaphore(self._decode_concurrency)
        self.download_slots = asyncio.Semaphore(self._download_concurrency)
        self.cache: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self.aliases: OrderedDict[tuple[str, str], tuple[Any, ...]] = OrderedDict()
        self.cache_bytes: int = 0
        self.cache_limit: int = self._cache_limit_bytes
        self.fetch_locks: list[asyncio.Lock] = [
            asyncio.Lock() for _ in range(DEFAULT_FETCH_LOCK_STRIPES)
        ]

    def _client(self) -> aiohttp.ClientSession:
        return create_pinned_media_session(
            total_timeout=self._http_timeout,
            legacy_tls=self._legacy_tls,
        )

    @classmethod
    def _warn(cls, stage: str, exc: BaseException) -> None:
        warn_media_download_failed(cls._warn_event, stage, exc)

    async def _fetch_plugin_media(
        self,
        ref_file: str,
        *,
        maximum: int,
        unavailable_code: str,
        download_failed_code: str,
        too_large_code: str,
    ) -> bytes:
        if self.plugin_bus is None or not hasattr(self.plugin_bus, "fetch_plugin_media"):
            raise Rejected(unavailable_code)
        raw = await self.plugin_bus.fetch_plugin_media(
            ref_file, kind=self._media_kind, max_bytes=maximum
        )
        if not raw or len(raw) > maximum:
            raise Rejected(too_large_code if raw else download_failed_code)
        return raw

    def _cache_variant(self) -> tuple[Any, ...]:
        return ()

    def cache_get(self, scope: str, ref: Any) -> Any | None:
        key = self.aliases.get((scope, ref.identity))
        if key not in self.cache:
            return None
        self.cache.move_to_end(key)
        return self.cache[key]

    async def _one(self, client: Any, ref: Any) -> Any:
        raise NotImplementedError

    async def cached_one(self, client: Any, ref: Any, scope: str) -> Any:
        variant = self._cache_variant()
        async with self.fetch_locks[hash((scope, ref.identity)) % len(self.fetch_locks)]:
            alias = self.aliases.get((scope, ref.identity))
            if alias in self.cache and alias[2:] == variant:
                self.cache.move_to_end(alias)
                return self.cache[alias]
            item = await self._one(client, ref)
            digest = item.digest or hashlib.sha256(item.data.encode()).hexdigest()
            key: tuple[Any, ...] = (scope, digest, *variant)
            if key not in self.cache:
                self.cache[key] = item
                self.cache_bytes += item.memory_bytes()
            self.aliases[(scope, ref.identity)] = key

            def evict(victim: tuple[Any, ...]) -> None:
                old = self.cache.pop(victim)
                self.cache_bytes -= old.memory_bytes()

            own = [k for k in self.cache if k[0] == scope]
            for victim in own[: -self._cache_per_scope_limit]:
                evict(victim)
            while self.cache and (
                self.cache_bytes > self.cache_limit or len(self.cache) > self._cache_max_entries
            ):
                evict(next(iter(self.cache)))
            # Remove aliases to evicted data; cap aliases independently of repeated identities.
            self.aliases = OrderedDict((k, v) for k, v in self.aliases.items() if v in self.cache)
            while len(self.aliases) > self._cache_max_aliases:
                self.aliases.popitem(last=False)
            return item


class LocalDiskLRUCache:
    """Bounded local-disk LRU cache with atomic writes, symlink guards, and mtime eviction."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int,
        max_entries: int = 512,
    ) -> None:
        if max_bytes <= 0 or max_entries <= 0:
            raise ValueError("max_bytes and max_entries must be positive")
        self.root = Path(root)
        self.max_bytes = int(max_bytes)
        self.max_entries = int(max_entries)

    @staticmethod
    def _validate_key(key: str) -> str:
        if (
            not isinstance(key, str)
            or key in {".", ".."}
            or ".." in key
            or not _SAFE_DISK_CACHE_KEY_RE.fullmatch(key)
        ):
            raise ValueError("invalid cache key")
        return key

    def _entry_path(self, key: str) -> Path:
        safe = self._validate_key(key)
        path = self.root / safe
        if path.is_symlink():
            raise ValueError("symlink cache entry forbidden")
        return path

    def get(self, key: str) -> bytes | None:
        path = self._entry_path(key)
        if not path.is_file():
            return None
        data = path.read_bytes()
        try:
            os.utime(path, None)
        except OSError:
            pass
        return data

    def put(self, key: str, data: bytes, *, protected: Collection[str] = ()) -> Path:
        if len(data) > self.max_bytes:
            raise ValueError("cache item exceeds max_bytes")
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._entry_path(key)
        fd, tmp_name = tempfile.mkstemp(prefix=".media-cache-", dir=str(self.root))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        keep = set(protected)
        keep.add(path.name)
        self.prune(protected=keep)
        return path

    def delete(self, key: str) -> bool:
        path = self._entry_path(key)
        if not path.exists():
            return False
        path.unlink()
        return True

    def total_bytes(self) -> int:
        if not self.root.is_dir():
            return 0
        total = 0
        for entry in self.root.iterdir():
            if entry.is_symlink() or not entry.is_file() or entry.name.startswith(".media-cache-"):
                continue
            try:
                total += entry.stat().st_size
            except OSError:
                continue
        return total

    def prune(self, *, protected: Collection[str] = ()) -> list[str]:
        if not self.root.is_dir():
            return []
        keep = set(protected)
        entries: list[tuple[int, str, int, Path]] = []
        total = 0
        for entry in self.root.iterdir():
            if entry.is_symlink() or not entry.is_file() or entry.name.startswith(".media-cache-"):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            total += st.st_size
            entries.append((st.st_mtime_ns, entry.name, st.st_size, entry))
        entries.sort(key=lambda row: (row[0], row[1]))
        evicted: list[str] = []
        remaining_count = len(entries)
        for _, name, size, path in entries:
            if total <= self.max_bytes and remaining_count <= self.max_entries:
                break
            if name in keep:
                continue
            try:
                path.unlink()
            except OSError:
                continue
            total -= size
            remaining_count -= 1
            evicted.append(name)
        return evicted


__all__ = [
    "BROWSER_AGENT",
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_FETCH_LOCK_STRIPES",
    "LocalDiskLRUCache",
    "MediaFetchBase",
    "MediaHTTPFailure",
    "PublicResolver",
    "build_legacy_cdn_ssl_context",
    "check_declared_byte_size",
    "create_pinned_media_session",
    "decode_bounded_base64_payload",
    "fetch_bounded_http_media",
    "warn_media_download_failed",
]
