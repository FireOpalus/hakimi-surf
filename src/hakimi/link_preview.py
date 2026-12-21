"""Bounded public-web title probe; validates every redirect hop and pins public DNS."""

import asyncio
import json
import logging
import os
import re
import time
import zlib
from collections.abc import Iterable
from contextlib import nullcontext
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

import aiohttp

from hakimi_plugin_sdk.x_tweet import (
    X_MAX_MEDIA_URLS,
    X_SUMMARY_MAX_CHARS,
    X_TWEET_PROVIDERS,
    XTweetRef,
    normalize_x_media_url,
    parse_fxtwitter_payload,
    parse_vxtwitter_payload,
    parse_x_tweet_url,
)

from .media import PublicResolver
from .net_safety import REDIRECT_STATUSES, validate_public_url
from .security import Rejected

log = logging.getLogger("hakimi")

WEB_TOOLS_PLUGIN_ID = "web_tools"
WEB_TOOLS_PREVIEW_ACTION = "web_tools.preview"
_REMOTE_CONNECTIVITY_ERRORS = frozenset(
    {
        "plugin_offline",
        "plugin_disabled",
        "action_not_found",
        "plugin_disconnected",
        "plugin_rpc_timeout",
    }
)


def is_web_tools_remote_only(*, remote_only: bool | None = None) -> bool:
    """Return True when strict remote-only web_tools execution is enabled."""
    if remote_only is not None:
        return bool(remote_only)
    return os.getenv("WEB_TOOLS_REMOTE_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}


def _bus_has_preview_tool(plugin_bus: Any) -> bool:
    if plugin_bus is None:
        return False
    has_tool = getattr(plugin_bus, "has_tool", None)
    if callable(has_tool):
        try:
            return bool(has_tool(WEB_TOOLS_PLUGIN_ID, WEB_TOOLS_PREVIEW_ACTION))
        except Exception:
            return False
    return False


def sanitize_previews_for_prompt(
    previews: Iterable[Any], *, limit: int = 2
) -> list[dict[str, str]]:
    """Strip internal metadata so prompts/gatekeeper only see `{title, description}`."""
    out: list[dict[str, str]] = []
    for item in previews:
        if not isinstance(item, dict):
            continue
        title = _clean_preview_text(str(item.get("title") or ""), 120)
        if not title:
            continue
        description = _clean_preview_text(str(item.get("description") or ""), 160)
        out.append({"title": title, "description": description})
        if len(out) >= limit:
            break
    return out


def _parse_remote_previews(raw_data: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_data, dict):
        return []
    raw_items = raw_data.get("previews")
    if not isinstance(raw_items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_items[:2]:
        if not isinstance(item, dict):
            continue
        title = _clean_preview_text(str(item.get("title") or ""), 120)
        if not title:
            continue
        description = _clean_preview_text(str(item.get("description") or ""), 160)
        entry: dict[str, Any] = {"title": title, "description": description}
        raw_tweet_id = str(item.get("x_tweet_id") or "").strip()
        raw_summary = str(item.get("x_summary") or "").strip()
        raw_provider = str(item.get("provider") or "").strip().lower()
        if (
            re.fullmatch(r"[0-9]{1,25}", raw_tweet_id)
            and raw_summary
            and raw_provider in X_TWEET_PROVIDERS
        ):
            raw_url = str(item.get("url") or "").strip()
            parsed_ref = parse_x_tweet_url(raw_url)
            canonical_url = (
                parsed_ref.canonical_url
                if parsed_ref is not None
                else f"https://x.com/i/status/{raw_tweet_id}"
            )
            media_urls: list[str] = []
            raw_media = item.get("x_media_urls")
            if isinstance(raw_media, list):
                for raw_media_url in raw_media:
                    clean_media = normalize_x_media_url(raw_media_url)
                    if clean_media and clean_media not in media_urls:
                        media_urls.append(clean_media)
                        if len(media_urls) >= X_MAX_MEDIA_URLS:
                            break
            entry.update(
                url=canonical_url,
                x_tweet_id=raw_tweet_id,
                x_summary=raw_summary[:X_SUMMARY_MAX_CHARS],
                x_media_urls=media_urls,
                provider=raw_provider,
            )
        out.append(entry)
    return out


def _clean_preview_text(value: str, limit: int) -> str:
    return re.sub(r"\s+", " ", value).strip()[:limit]


class Head(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.title = ""
        self.og_title = ""
        self.description = ""
        self.og_description = ""

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs = {str(k).lower(): str(v) for k, v in attrs if k is not None and v is not None}
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            content = attrs.get("content", "")
            if key in {"og:title", "twitter:title"} and not self.og_title:
                self.og_title = _clean_preview_text(content, 120)
            elif key == "description" and not self.description:
                self.description = _clean_preview_text(content, 160)
            elif key in {"og:description", "twitter:description"} and not self.og_description:
                self.og_description = _clean_preview_text(content, 160)

    def handle_endtag(self, tag):
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, text):
        if self.in_title and len(self.title) < 120:
            self.title = (self.title + text)[:120]

    def result(self) -> dict | None:
        title = _clean_preview_text(self.title, 120) or self.og_title
        if not title:
            return None
        description = self.description or self.og_description
        return {"title": title, "description": description}


def public_url(url):
    return (
        validate_public_url(
            url,
            schemes=("https", "http"),
            max_length=2048,
            allow_fragment=True,
            allow_ip_literal=True,
            require_dotted_domain=True,
            blocked_hosts=("b23.tv", "bilibili.com"),
            blocked_suffixes=(".bilibili.com",),
        )
        is not None
    )


async def _read_bounded_content(
    content: Any,
    max_bytes: int,
    *,
    strict: bool,
    chunk_size: int = 8192,
) -> bytes | None:
    """Read an aiohttp response stream in bounded chunks until EOF (or max_bytes).

    - When ``strict=True``: reads until EOF and returns ``None`` if total raw bytes
      exceed ``max_bytes``.
    - When ``strict=False``: accumulates chunks until EOF or ``max_bytes`` bytes,
      returning the bounded prefix without failing on oversized bodies.
    """
    if max_bytes <= 0:
        return b""
    # Real aiohttp StreamReader / EmptyStreamReader (and streaming test doubles)
    # expose iter_chunked/at_eof and return b"" at EOF across repeated read(n) calls.
    if callable(getattr(content, "iter_chunked", None)) or callable(
        getattr(content, "at_eof", None)
    ):
        buf = bytearray()
        while True:
            remaining = max_bytes - len(buf)
            if remaining <= 0:
                if not strict:
                    break
                extra = await content.read(1)
                if extra:
                    return None
                break
            to_read = min(chunk_size, remaining + (1 if strict else 0))
            chunk = await content.read(to_read)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                if strict:
                    return None
                del buf[max_bytes:]
                break
        return bytes(buf)
    # Single-shot fallback for minimal unit-test stubs that only implement stateless read(n).
    chunk = await content.read(max_bytes + 1 if strict else max_bytes)
    if not chunk:
        return b""
    if len(chunk) > max_bytes:
        return None if strict else bytes(chunk[:max_bytes])
    return bytes(chunk)


def _decode_bytes(raw: bytes, encoding: str, *, max_length: int = 65536) -> bytes:
    enc = encoding.strip().lower()
    if enc == "gzip":
        return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, max_length=max_length)
    if enc == "deflate":
        try:
            return zlib.decompressobj().decompress(raw, max_length=max_length)
        except zlib.error:
            return zlib.decompressobj(-zlib.MAX_WBITS).decompress(raw, max_length=max_length)
    if enc in {"", "identity"}:
        return raw[:max_length]
    return b""


def _decode_html(raw: bytes, encoding: str, content_type: str) -> str:
    decoded = _decode_bytes(raw, encoding, max_length=65536)
    if not decoded:
        return ""
    charset = "utf-8"
    match = re.search(r"charset=([a-z0-9_\-]+)", content_type, re.I)
    if match:
        candidate = match[1].lower()
        if candidate in {"gbk", "gb2312", "gb18030"}:
            charset = "gb18030"
    return decoded.decode(charset, "replace")


def _extract_urls(text: str) -> list[str]:
    matches = re.findall(r'https?://[^\s<>"\'\]，。！？；、（）]+', text)
    cleaned = [u.rstrip("。，！？；、）》)") for u in matches]
    return list(dict.fromkeys(u for u in cleaned if u))[:2]


async def preview_links(
    text,
    slots=None,
    *,
    budget_seconds: float = 0.8,
    plugin_bus: Any = None,
    remote_only: bool | None = None,
    extra_urls: list[str] | tuple[str, ...] | None = None,
):
    combined: list[str] = []
    if extra_urls:
        for item in extra_urls:
            if isinstance(item, str) and (cleaned := item.strip()) and cleaned not in combined:
                combined.append(cleaned)
    for item in _extract_urls(text or ""):
        if item not in combined:
            combined.append(item)
    urls = combined[:2]
    if not urls:
        return []

    strict_remote = is_web_tools_remote_only(remote_only=remote_only)
    if _bus_has_preview_tool(plugin_bus):
        remote_budget = min(max(float(budget_seconds), 0.2), 5.0)
        try:
            async with (
                asyncio.timeout(max(float(budget_seconds), 0.2) + 0.5),
                slots or nullcontext(),
            ):
                res = await plugin_bus.invoke_tool(
                    WEB_TOOLS_PLUGIN_ID,
                    WEB_TOOLS_PREVIEW_ACTION,
                    {"urls": urls, "budget_seconds": remote_budget},
                    max_request_blob_bytes=0,
                    max_response_blob_bytes=0,
                    timeout=remote_budget + 0.5,
                )
            return _parse_remote_previews(getattr(res, "data", res))
        except TimeoutError:
            return []
        except Rejected as exc:
            code = str(exc)
            if code in {"ssrf_blocked", "preview_failed"}:
                return []
            if code in _REMOTE_CONNECTIVITY_ERRORS:
                if strict_remote:
                    raise Rejected("web_tools_remote_unavailable") from None
                log.debug("event=link_preview_remote_fallback reason=%s", code)
            elif strict_remote:
                raise Rejected("web_tools_remote_unavailable") from None
            else:
                return []
        except Exception as exc:
            if strict_remote:
                raise Rejected("web_tools_remote_unavailable") from None
            log.debug("event=link_preview_remote_fallback type=%s", type(exc).__name__)
    elif strict_remote:
        raise Rejected("web_tools_remote_unavailable")

    headers = {
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
        "Accept-Encoding": "gzip, deflate, identity",
        "User-Agent": "Mozilla/5.0 (compatible; HakimiPreview/1.4)",
    }
    x_headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate, identity",
        "User-Agent": "Mozilla/5.0 (compatible; HakimiPreview/1.4)",
    }

    async def fetch_x_tweet(client, ref: XTweetRef, remaining_budget: float):
        deadline = time.monotonic() + max(0.2, float(remaining_budget))
        primary_budget = min(max(0.4, float(remaining_budget) * 0.65), 3.0)
        for api_url, parser_fn, slot in (
            (ref.fxtwitter_api_url, parse_fxtwitter_payload, primary_budget),
            (ref.vxtwitter_api_url, parse_vxtwitter_payload, None),
        ):
            left = deadline - time.monotonic()
            if left < 0.15:
                break
            step_budget = min(left, slot) if slot is not None else left
            try:
                async with asyncio.timeout(step_budget):
                    current_api = api_url
                    for _ in range(2):
                        if not public_url(current_api):
                            break
                        async with client.get(
                            current_api, allow_redirects=False, headers=x_headers
                        ) as response:
                            if response.status in REDIRECT_STATUSES:
                                location = response.headers.get("Location", "").strip()
                                if not location:
                                    break
                                current_api = urljoin(current_api, location)
                                continue
                            ctype = response.headers.get("Content-Type", "").lower()
                            if response.status != 200 or not any(
                                tok in ctype for tok in ("application/json", "text/json", "+json")
                            ):
                                break
                            raw = await _read_bounded_content(
                                response.content, 131_072, strict=True
                            )
                            if not raw:
                                break
                            decoded = _decode_bytes(
                                raw,
                                response.headers.get("Content-Encoding", "identity"),
                                max_length=262_144,
                            )
                            if not decoded:
                                break
                            payload = json.loads(decoded.decode("utf-8", "replace"))
                            parsed_tweet = parser_fn(payload, ref)
                            if parsed_tweet is not None:
                                return parsed_tweet.to_preview_dict()
                            break
            except Exception:
                continue
        return None

    async def fetch(client, url):
        current = url
        deadline = time.monotonic() + max(0.2, float(budget_seconds))
        try:
            for _ in range(4):
                if not public_url(current):
                    return None
                tweet_ref = parse_x_tweet_url(current)
                if tweet_ref is not None:
                    return await fetch_x_tweet(
                        client, tweet_ref, max(0.2, deadline - time.monotonic())
                    )
                async with client.get(current, allow_redirects=False, headers=headers) as response:
                    if response.status in REDIRECT_STATUSES:
                        location = response.headers.get("Location", "").strip()
                        if not location:
                            return None
                        current = urljoin(current, location)
                        continue
                    ctype = response.headers.get("Content-Type", "").lower()
                    if response.status != 200 or not any(
                        token in ctype for token in ("text/html", "application/xhtml+xml")
                    ):
                        return None
                    raw = await _read_bounded_content(response.content, 32768, strict=False)
                    if not raw:
                        return None
                    text_body = _decode_html(
                        raw, response.headers.get("Content-Encoding", "identity"), ctype
                    )
                    if not text_body:
                        return None
                    head = Head()
                    head.feed(text_body)
                    return head.result()
            return None
        except Exception:
            return None

    try:
        async with asyncio.timeout(budget_seconds), slots or nullcontext():
            async with aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(
                    resolver=PublicResolver(), use_dns_cache=False, limit=2
                ),
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
                timeout=aiohttp.ClientTimeout(total=budget_seconds),
            ) as client:
                return [p for p in await asyncio.gather(*(fetch(client, u) for u in urls)) if p]
    except TimeoutError:
        return []
