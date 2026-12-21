"""Tests for lightweight X / Twitter single-tweet link reading via web_tools."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import aiohttp
import httpx
import pytest
from aiohttp.base_protocol import BaseProtocol

from hakimi.bot_server import assemble_chat_input
from hakimi.debounce_policy import DebounceConfig
from hakimi.link_preview import preview_links, sanitize_previews_for_prompt
from hakimi.media import ModelImage
from hakimi.rest_policy import RestHoursConfig
from hakimi.routing import RouteDecision
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi.web_search import WebSearchConfig
from hakimi_plugin_sdk.x_tweet import (
    normalize_x_media_url,
    parse_fxtwitter_payload,
    parse_vxtwitter_payload,
    parse_x_tweet_url,
)
from plugins.web_tools.preview import preview_urls
from tests.fakes import FakeBili
from tests.test_plugin_web_tools import _connected_web_tools


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


def _sample_fx_payload(
    *,
    tweet_id: str = "2134396218159878492",
    text: str = "We definitely should release 哈基米 theme in @antigravity",
    sensitive: bool = False,
    quote: dict[str, Any] | None = None,
    article: dict[str, Any] | None = None,
    poll: dict[str, Any] | None = None,
    community_note: Any = None,
) -> dict[str, Any]:
    return {
        "code": 200,
        "message": "OK",
        "tweet": {
            "url": f"https://x.com/SicongJiang25/status/{tweet_id}",
            "id": tweet_id,
            "text": text,
            "author": {
                "name": "Sicong Jiang",
                "screen_name": "SicongJiang25",
            },
            "created_at": "Sat Dec 19 21:11:28 +0000 2026",
            "replying_to": "eliza_huang",
            "likes": 376,
            "retweets": 13,
            "replies": 18,
            "views": 17812,
            "possibly_sensitive": sensitive,
            "media": {
                "photos": [
                    {
                        "type": "photo",
                        "url": "https://pbs.twimg.com/media/HZ7mDEMXUAAMVGA.jpg?name=orig",
                        "altText": "Hakimi theme preview",
                    }
                ]
            },
            "quote": quote,
            "article": article,
            "poll": poll,
            "community_note": community_note,
        },
    }


def _sample_vx_payload(
    *,
    tweet_id: str = "2134396218159878492",
    text: str = "We definitely should release 哈基米 theme in @antigravity",
    sensitive: bool = False,
) -> dict[str, Any]:
    return {
        "tweetID": tweet_id,
        "tweetURL": f"https://twitter.com/SicongJiang25/status/{tweet_id}",
        "user_name": "Sicong Jiang",
        "user_screen_name": "SicongJiang25",
        "date": "Sat Dec 19 21:11:28 +0000 2026",
        "replyingTo": "eliza_huang",
        "text": text,
        "likes": 377,
        "retweets": 13,
        "replies": 18,
        "possibly_sensitive": sensitive,
        "media_extended": [
            {
                "type": "image",
                "url": "https://pbs.twimg.com/media/HZ7mDEMXUAAMVGA.jpg",
                "altText": "Theme screenshot",
            }
        ],
    }


# ---------------------------------------------------------------------------
# 1. Pure URL Matching, Media Normalization & JSON Parsers
# ---------------------------------------------------------------------------


def test_parse_x_tweet_url_variants_and_rejections():
    ref1 = parse_x_tweet_url("https://x.com/SicongJiang25/status/2134396218159878492?s=20&t=abc")
    assert ref1 is not None
    assert ref1.screen_name == "SicongJiang25"
    assert ref1.tweet_id == "2134396218159878492"
    assert ref1.canonical_url == "https://x.com/SicongJiang25/status/2134396218159878492"
    assert (
        ref1.fxtwitter_api_url
        == "https://api.fxtwitter.com/SicongJiang25/status/2134396218159878492"
    )
    assert (
        ref1.vxtwitter_api_url
        == "https://api.vxtwitter.com/SicongJiang25/status/2134396218159878492"
    )

    for variant in (
        "https://mobile.twitter.com/SicongJiang25/statuses/2134396218159878492/photo/1",
        "https://fxtwitter.com/SicongJiang25/status/2134396218159878492/video/1",
        "https://vxtwitter.com/SicongJiang25/status/2134396218159878492",
        "https://fixupx.com/SicongJiang25/status/2134396218159878492",
    ):
        parsed = parse_x_tweet_url(variant)
        assert parsed is not None
        assert parsed.tweet_id == "2134396218159878492"

    ref_i = parse_x_tweet_url("https://x.com/i/web/status/2134396218159878492")
    assert ref_i is not None
    assert ref_i.screen_name == "i"
    assert ref_i.fxtwitter_api_url == "https://api.fxtwitter.com/status/2134396218159878492"
    assert ref_i.vxtwitter_api_url == "https://api.vxtwitter.com/i/status/2134396218159878492"

    for invalid in (
        "https://x.com/home",
        "https://x.com/SicongJiang25",
        "https://x.com/SicongJiang25/status/notanumber",
        "https://user:pass@x.com/SicongJiang25/status/12345",
        "https://x.com:8443/SicongJiang25/status/12345",
        "https://x.com/SicongJiang25/status/12345/../../admin",
        "https://evil-x.com/SicongJiang25/status/12345",
        "ftp://x.com/SicongJiang25/status/12345",
    ):
        assert parse_x_tweet_url(invalid) is None


def test_normalize_x_media_url_downsizes_orig_and_rejects_unsafe():
    assert (
        normalize_x_media_url("https://pbs.twimg.com/media/HZ7mDEMXUAAMVGA.jpg?name=orig")
        == "https://pbs.twimg.com/media/HZ7mDEMXUAAMVGA.jpg?name=large"
    )
    assert (
        normalize_x_media_url("https://pbs.twimg.com/media/ABC.png?format=png&name=orig")
        == "https://pbs.twimg.com/media/ABC.png?format=png&name=large"
    )
    for bad in (
        "http://pbs.twimg.com/media/ABC.jpg",
        "https://evil.example/media/ABC.jpg",
        "https://pbs.twimg.com/profile_images/123/avatar.jpg",
        "https://pbs.twimg.com/media/../secret.jpg",
        "https://pbs.twimg.com:8443/media/ABC.jpg",
        "https://pbs.twimg.com/media/ABC.jpg#frag",
        "https://user@pbs.twimg.com/media/ABC.jpg",
    ):
        assert normalize_x_media_url(bad) == ""


def test_parse_fxtwitter_and_vxtwitter_payloads_and_sanitization():
    ref = parse_x_tweet_url("https://x.com/SicongJiang25/status/2134396218159878492")
    assert ref is not None

    fx = parse_fxtwitter_payload(
        _sample_fx_payload(
            text="看看 [AT:12345] [MEME:cat] [CQ:at,qq=1] 哈基米主题",
            quote={
                "author": {"name": "Eliza", "screen_name": "eliza_huang"},
                "text": "Any theme ideas?",
            },
            poll={
                "choices": [
                    {"label": "Yes", "percentage": 92.4},
                    {"label": "No", "percentage": 7.6},
                ]
            },
            community_note={"text": "Public demo preview."},
        ),
        ref,
    )
    assert fx is not None
    assert fx.provider == "fxtwitter"
    assert fx.title == "Sicong Jiang (@SicongJiang25) on X"
    assert "[AT:" not in fx.summary
    assert "[MEME:" not in fx.summary
    assert "[CQ:" not in fx.summary
    assert "引用推文：@eliza_huang：Any theme ideas?" in fx.summary
    assert "投票：Yes(92%) / No(8%)" in fx.summary
    assert "社区注释：Public demo preview." in fx.summary
    assert fx.media_urls == ("https://pbs.twimg.com/media/HZ7mDEMXUAAMVGA.jpg?name=large",)

    # Sensitive tweet skips auto image download.
    fx_sens = parse_fxtwitter_payload(_sample_fx_payload(sensitive=True), ref)
    assert fx_sens is not None
    assert fx_sens.media_urls == ()
    assert "跳过自动抓图" in fx_sens.summary

    # X Article with empty main text still parses cleanly.
    fx_art = parse_fxtwitter_payload(
        _sample_fx_payload(
            text="",
            article={"title": "Deep Dive on Agents", "preview_text": "Long article summary."},
        ),
        ref,
    )
    assert fx_art is not None
    assert "长文《Deep Dive on Agents》：Long article summary." in fx_art.summary

    # VxTwitter schema parses cleanly too.
    vx = parse_vxtwitter_payload(_sample_vx_payload(), ref)
    assert vx is not None
    assert vx.provider == "vxtwitter"
    assert "哈基米 theme" in vx.summary
    assert vx.media_urls == ("https://pbs.twimg.com/media/HZ7mDEMXUAAMVGA.jpg",)

    # Not-found / error payloads return None.
    assert (
        parse_fxtwitter_payload({"code": 404, "message": "NOT_FOUND", "tweet": None}, ref) is None
    )
    assert parse_vxtwitter_payload({"error": "Tweet not found"}, ref) is None


# ---------------------------------------------------------------------------
# 2. web_tools.preview X Fallback, Redirects, SSRF & Size Bounds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_tools_preview_x_fxtwitter_and_vxtwitter_fallback():
    seen_hosts: list[str] = []
    fx_fail = {"mode": "ok"}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "t.co":
            return httpx.Response(
                302,
                headers={"Location": "https://x.com/SicongJiang25/status/2134396218159878492"},
            )
        if request.url.host == "api.fxtwitter.com":
            if fx_fail["mode"] == "ok":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    content=json.dumps(_sample_fx_payload()).encode("utf-8"),
                )
            if fx_fail["mode"] == "error":
                return httpx.Response(503, headers={"Content-Type": "text/plain"}, content=b"down")
            if fx_fail["mode"] == "timeout":
                await asyncio.sleep(1.0)
                return httpx.Response(200)
            if fx_fail["mode"] == "ssrf":
                return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})
            if fx_fail["mode"] == "huge":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    stream=_ChunkStream([b" " * 80_000, b" " * 80_000]),
                )
        if request.url.host == "api.vxtwitter.com":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=json.dumps(_sample_vx_payload()).encode("utf-8"),
            )
        raise AssertionError(f"unexpected request to {request.url}")

    async def dns_resolver(_host: str, _port: int):
        return ["93.184.216.34"]

    transport = httpx.MockTransport(handler)

    # 1) Direct X URL hits api.fxtwitter.com without touching x.com HTML.
    out = await preview_urls(
        ["https://x.com/SicongJiang25/status/2134396218159878492"],
        budget_seconds=2.0,
        transport=transport,
        dns_resolver=dns_resolver,
    )
    assert len(out.previews) == 1
    assert out.previews[0]["provider"] == "fxtwitter"
    assert out.previews[0]["x_tweet_id"] == "2134396218159878492"
    assert "哈基米 theme" in out.previews[0]["x_summary"]
    assert not any(h.startswith("x.com/") for h in seen_hosts)

    # 2) FixTweet 503 automatically falls back to api.vxtwitter.com.
    fx_fail["mode"] = "error"
    out_fb = await preview_urls(
        ["https://x.com/SicongJiang25/status/2134396218159878492"],
        budget_seconds=2.0,
        transport=transport,
        dns_resolver=dns_resolver,
    )
    assert len(out_fb.previews) == 1
    assert out_fb.previews[0]["provider"] == "vxtwitter"

    # 3) FixTweet timeout splits budget and falls back to api.vxtwitter.com.
    fx_fail["mode"] = "timeout"
    out_to = await preview_urls(
        ["https://x.com/SicongJiang25/status/2134396218159878492"],
        budget_seconds=1.2,
        transport=transport,
        dns_resolver=dns_resolver,
    )
    assert len(out_to.previews) == 1
    assert out_to.previews[0]["provider"] == "vxtwitter"

    # 4) Shortener redirect landing on x.com/status resolves via X adapter.
    fx_fail["mode"] = "ok"
    out_short = await preview_urls(
        ["https://t.co/abc123"],
        budget_seconds=2.0,
        transport=transport,
        dns_resolver=dns_resolver,
    )
    assert len(out_short.previews) == 1
    assert out_short.previews[0]["x_tweet_id"] == "2134396218159878492"

    # 5) SSRF redirect from upstream API is blocked immediately (no fallback bypass).
    fx_fail["mode"] = "ssrf"
    out_ssrf = await preview_urls(
        ["https://x.com/SicongJiang25/status/2134396218159878492"],
        budget_seconds=2.0,
        transport=transport,
        dns_resolver=dns_resolver,
    )
    assert out_ssrf.previews == []
    assert out_ssrf.ssrf_blocked_count == 1

    # 6) Oversized response on fxtwitter falls back to vxtwitter cleanly.
    fx_fail["mode"] = "huge"
    out_huge = await preview_urls(
        ["https://x.com/SicongJiang25/status/2134396218159878492"],
        budget_seconds=2.0,
        transport=transport,
        dns_resolver=dns_resolver,
    )
    assert len(out_huge.previews) == 1
    assert out_huge.previews[0]["provider"] == "vxtwitter"


@pytest.mark.asyncio
async def test_remote_plugin_bus_preview_links_preserves_x_fields_and_sanitizes_prompt(
    settings, store, monkeypatch
):
    def mock_net(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.fxtwitter.com":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=json.dumps(_sample_fx_payload()).encode("utf-8"),
            )
        if request.url.host == "blog.example":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                content=b"<html><head><title>Plain Blog</title></head></html>",
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        "hakimi.link_preview.aiohttp.ClientSession",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should use remote plugin")),
    )
    async with _connected_web_tools(
        settings,
        store,
        transport=httpx.MockTransport(mock_net),
        dns_resolver=lambda _h, _p: _async_return(["93.184.216.34"]),
    ) as (bus, _plugin):
        previews = await preview_links(
            "快看 https://x.com/SicongJiang25/status/2134396218159878492 和 https://blog.example/1",
            plugin_bus=bus,
            budget_seconds=2.0,
        )
        assert len(previews) == 2
        x_item = next(p for p in previews if "x_tweet_id" in p)
        blog_item = next(p for p in previews if "x_tweet_id" not in p)
        assert x_item["provider"] == "fxtwitter"
        assert x_item["x_media_urls"] == [
            "https://pbs.twimg.com/media/HZ7mDEMXUAAMVGA.jpg?name=large"
        ]
        assert blog_item == {"title": "Plain Blog", "description": ""}

        # Prompt sanitizer strips internal X metadata cleanly.
        prompt_only = sanitize_previews_for_prompt(previews)
        assert prompt_only == [
            {"title": x_item["title"], "description": x_item["description"]},
            {"title": "Plain Blog", "description": ""},
        ]


def _chunked_stream_reader(chunks: list[bytes]) -> aiohttp.StreamReader:
    """Build a real aiohttp.StreamReader delivering one chunk per event-loop tick."""
    loop = asyncio.get_running_loop()
    protocol = BaseProtocol(loop=loop)
    protocol.connection_made(
        SimpleNamespace(
            pause_reading=lambda: None,
            resume_reading=lambda: None,
            is_closing=lambda: False,
            get_extra_info=lambda *_a, **_kw: None,
        )
    )
    reader = aiohttp.StreamReader(protocol, limit=2**16, loop=loop)

    async def _feed() -> None:
        for chunk in chunks:
            reader.feed_data(chunk)
            await asyncio.sleep(0)
        reader.feed_eof()

    asyncio.create_task(_feed())
    return reader


def _split_bytes(data: bytes, chunk_size: int) -> list[bytes]:
    return [data[i : i + chunk_size] for i in range(0, len(data), chunk_size)]


@pytest.mark.asyncio
async def test_local_fallback_preview_links_resolves_x_via_fx_then_vx(monkeypatch):
    seen_urls: list[str] = []

    class _FakeResp:
        def __init__(self, status: int, chunks: list[bytes], ctype: str = "application/json"):
            self.status = status
            self.headers = {"Content-Type": ctype, "Content-Encoding": "identity"}
            self.content = _chunked_stream_reader(chunks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    class _FakeSession:
        def __init__(self, **kwargs):
            self.connector = kwargs["connector"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            await self.connector.close()

        def get(self, url: str, **_kw):
            seen_urls.append(url)
            if "api.fxtwitter.com" in url:
                return _FakeResp(503, [b"unavailable"], "text/plain")
            if "api.vxtwitter.com" in url:
                payload_bytes = json.dumps(_sample_vx_payload()).encode("utf-8")
                return _FakeResp(200, _split_bytes(payload_bytes, 37))
            raise AssertionError(f"unexpected local fetch: {url}")

    monkeypatch.setattr("hakimi.link_preview.aiohttp.ClientSession", _FakeSession)
    previews = await preview_links(
        "https://x.com/SicongJiang25/status/2134396218159878492",
        budget_seconds=2.0,
    )
    assert len(previews) == 1
    assert previews[0]["provider"] == "vxtwitter"
    assert previews[0]["x_tweet_id"] == "2134396218159878492"
    assert any("api.fxtwitter.com" in u for u in seen_urls)
    assert any("api.vxtwitter.com" in u for u in seen_urls)


@pytest.mark.asyncio
async def test_local_link_preview_real_aiohttp_stream_reader_chunked_and_bounds(monkeypatch):
    """Verify real multi-chunk aiohttp.StreamReader reads to EOF with strict/non-strict caps."""
    fx_bytes = json.dumps(_sample_fx_payload()).encode("utf-8")
    vx_bytes = json.dumps(_sample_vx_payload()).encode("utf-8")
    # Pad valid JSON to exact 131_072 byte boundary and 131_073 byte overflow.
    exact_fx_bytes = fx_bytes + b" " * (131_072 - len(fx_bytes))
    assert len(exact_fx_bytes) == 131_072
    oversized_fx_bytes = exact_fx_bytes + b" "
    assert len(oversized_fx_bytes) == 131_073

    mode = {"fx": "chunked_ok"}

    class _StreamResp:
        def __init__(self, status: int, chunks: list[bytes], ctype: str):
            self.status = status
            self.headers = {"Content-Type": ctype, "Content-Encoding": "identity"}
            self.content = _chunked_stream_reader(chunks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    class _StreamSession:
        def __init__(self, **kwargs):
            self.connector = kwargs["connector"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            await self.connector.close()

        def get(self, url: str, **_kw):
            if "api.fxtwitter.com" in url:
                if mode["fx"] == "chunked_ok":
                    return _StreamResp(200, _split_bytes(fx_bytes, 29), "application/json")
                if mode["fx"] == "exact_limit":
                    return _StreamResp(200, _split_bytes(exact_fx_bytes, 4096), "application/json")
                if mode["fx"] == "oversized":
                    return _StreamResp(
                        200, _split_bytes(oversized_fx_bytes, 4096), "application/json"
                    )
            if "api.vxtwitter.com" in url:
                return _StreamResp(200, _split_bytes(vx_bytes, 31), "application/json")
            if "chunked.example/small" in url:
                html_chunks = [
                    b"<!doctype html><html>",
                    b"<head><meta charset='utf-8'>",
                    b"<title>Chunked ",
                    b"HTML Title</title>",
                    b'<meta name="description" content="Split across chunks">',
                    b"</head><body>ok</body></html>",
                ]
                return _StreamResp(200, html_chunks, "text/html; charset=utf-8")
            if "chunked.example/large" in url:
                head = (
                    b"<html><head><title>Large Page Title</title>"
                    b'<meta name="description" content="Head fits in 32 KiB"></head><body>'
                )
                return _StreamResp(
                    200,
                    [head[:25], head[25:], b"A" * 20_000, b"B" * 30_000, b"</body></html>"],
                    "text/html; charset=utf-8",
                )
            raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr("hakimi.link_preview.aiohttp.ClientSession", _StreamSession)

    # 0. Sanity-check that single aiohttp.StreamReader.read(131_072) only returns chunk 1,
    #    confirming the test truly exercises multi-chunk looping rather than single-shot reads.
    probe_chunks = _split_bytes(fx_bytes, 29)
    assert len(probe_chunks) > 5
    first_chunk_only = await _chunked_stream_reader(probe_chunks).read(131_072)
    assert first_chunk_only == probe_chunks[0]

    # 1. Multi-chunk FixTweet JSON reads all chunks to EOF cleanly.
    p_fx = await preview_links(
        "https://x.com/SicongJiang25/status/2134396218159878492", budget_seconds=2.0
    )
    assert len(p_fx) == 1
    assert p_fx[0]["provider"] == "fxtwitter"
    assert "哈基米 theme" in p_fx[0]["x_summary"]

    # 2. Exact 131_072 byte FixTweet JSON succeeds.
    mode["fx"] = "exact_limit"
    p_exact = await preview_links(
        "https://x.com/SicongJiang25/status/2134396218159878492", budget_seconds=2.0
    )
    assert len(p_exact) == 1
    assert p_exact[0]["provider"] == "fxtwitter"

    # 3. 131_073 byte (1 byte over cap) FixTweet JSON aborts strictly and falls back to VxTwitter!
    mode["fx"] = "oversized"
    p_over = await preview_links(
        "https://x.com/SicongJiang25/status/2134396218159878492", budget_seconds=2.0
    )
    assert len(p_over) == 1
    assert p_over[0]["provider"] == "vxtwitter"

    # 4. Chunked HTML reads past chunk 1 until EOF, and oversized HTML parses first 32 KiB cleanly.
    p_html = await preview_links(
        "https://chunked.example/small 和 https://chunked.example/large", budget_seconds=2.0
    )
    assert p_html == [
        {"title": "Chunked HTML Title", "description": "Split across chunks"},
        {"title": "Large Page Title", "description": "Head fits in 32 KiB"},
    ]


# ---------------------------------------------------------------------------
# 3. End-to-End Service Turn Integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_turn_resolves_x_tweet_skips_url_context_loads_photo_and_handles_safety(
    settings, store, message, monkeypatch
):
    await store.runtime.web_search.save(WebSearchConfig(enabled=True, daily_limit=10))
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    settings.images_enabled = True
    settings.group_policies["onebot:40000"] = "smart_reply"
    await store.runtime.set_debounce(
        DebounceConfig(
            group_debounce_seconds=0.0,
            mention_debounce_seconds=0.0,
            ordinary_incomplete_seconds=0.0,
            mention_incomplete_seconds=0.0,
            group_debounce_max_seconds=0.0,
        )
    )

    sent_payloads: list[dict[str, Any]] = []
    sent_images: list[list[Any]] = []
    read_urls_calls: list[list[str]] = []
    screen_source_calls: list[dict[str, Any]] = []
    loaded_image_refs: list[list[str]] = []
    block_source = {"reject": False}

    class _FakeAI:
        async def screen(
            self,
            payload,
            subject,
            *,
            purpose="message",
            images=None,
            message=None,
            audit_id=None,
            **_kw,
        ):
            if purpose == "source":
                screen_source_calls.append({"payload": payload, "images": list(images or ())})
                if block_source["reject"]:
                    raise Rejected("prompt_injection")
                return "ok"
            if audit_id:
                await store.runtime.filters.record(
                    message,
                    payload,
                    {"result": "chat", "reason": "ok"},
                    "production",
                    audit_id=audit_id,
                )
            return RouteDecision("chat", tier=1)

        async def read_urls(self, urls, subject, *, context_hint="", read_trace=None, **_kw):
            read_urls_calls.append(list(urls))
            if read_trace is not None:
                read_trace["provider"] = "url_context"
            return "普通网页正文摘要。\n参考页面：example.org"

        async def generate(self, payload, *_a, images=None, **_kw):
            sent_payloads.append(dict(payload))
            sent_images.append(list(images or ()))
            return json.dumps(
                {"bubbles": ["哇居然有人在推上喊着要发哈基米主题！"], "abstain": False}
            )

        async def summarize(self, *_a, **_kw):
            return ""

    class _FakeSender:
        async def send(self, *_a, **_kw):
            return {"message_id": "9101"}

    rich_x_preview = {
        "url": "https://x.com/SicongJiang25/status/2134396218159878492",
        "title": "Sicong Jiang (@SicongJiang25) on X",
        "description": "We definitely should release 哈基米 theme in @antigravity",
        "x_tweet_id": "2134396218159878492",
        "x_summary": (
            "X 推文｜Sicong Jiang (@SicongJiang25)\n"
            "正文：We definitely should release 哈基米 theme in @antigravity"
        ),
        "x_media_urls": ["https://pbs.twimg.com/media/HZ7mDEMXUAAMVGA.jpg?name=large"],
        "provider": "fxtwitter",
    }

    svc = Service(settings, store, _FakeAI(), FakeBili(), _FakeSender())
    fake_img = ModelImage(
        data="ZmFrZQ==", mime_type="image/jpeg", thumbnail="ZmFrZQ==", digest="abc"
    )

    async def _fake_load_results(refs, **_kw):
        loaded_image_refs.append([r.url for r in refs])
        return [fake_img for _ in refs]

    svc.images = SimpleNamespace(load_results=_fake_load_results)

    # Case 1: enrich() returns rich X preview -> grounded without calling ai.read_urls, loads photo.
    monkeypatch.setattr(
        "hakimi.service.preview_links", lambda *_a, **_kw: _async_return([dict(rich_x_preview)])
    )
    try:
        msg1 = message.model_copy(
            update={
                "event_id": "x-turn-1",
                "kind": "group",
                "conversation_id": "40000",
                "addressed": True,
                "text": "快看这条推 https://x.com/SicongJiang25/status/2134396218159878492",
                "command_text": "",
            }
        )
        assert await svc.accept(msg1) == "accepted"
        await svc.process(await store.claim())

        assert read_urls_calls == []
        assert sent_payloads[-1]["url_context_status"] == "grounded"
        assert "哈基米 theme" in sent_payloads[-1]["url_context_findings"]
        assert "参考页面：x.com" in sent_payloads[-1]["url_context_findings"]
        assert sent_payloads[-1]["web_preview_untrusted"] == [
            {
                "title": "Sicong Jiang (@SicongJiang25) on X",
                "description": "We definitely should release 哈基米 theme in @antigravity",
            }
        ]
        assert loaded_image_refs[-1] == [
            "https://pbs.twimg.com/media/HZ7mDEMXUAAMVGA.jpg?name=large"
        ]
        assert len(sent_images[-1]) == 1
        assert len(screen_source_calls) == 1
        assert len(screen_source_calls[0]["images"]) == 1
        prompt1 = assemble_chat_input(sent_payloads[-1], msg1, settings)
        assert "url_context_findings" in prompt1
        assert "X 推文配图" in prompt1
        audits = await store.runtime.filters.recent_audit(limit=5)
        assert audits[0]["web_search"] == {
            "status": "grounded",
            "trigger": "url_context",
            "provider": "fxtwitter",
        }

        # Case 2: enrich() timed out ([]) -> Phase 4 fallback calls preview_links(budget=5.0),
        # merges with a second non-X URL read via ai.read_urls.
        fallback_budgets: list[float] = []

        async def _fallback_preview(
            _text, _slots=None, *, budget_seconds=1.8, extra_urls=None, **_kw
        ):
            fallback_budgets.append(budget_seconds)
            if extra_urls and any("x.com" in u for u in extra_urls):
                return [dict(rich_x_preview)]
            return []

        monkeypatch.setattr("hakimi.service.preview_links", lambda *_a, **_kw: _async_return([]))
        monkeypatch.setattr("hakimi.service_turn_lookup.preview_links", _fallback_preview)

        msg2 = msg1.model_copy(
            update={
                "event_id": "x-turn-2",
                "created_at": msg1.created_at + 10,
                "text": "对比 https://x.com/SicongJiang25/status/2134396218159878492 和 https://example.org/doc",
            }
        )
        assert await svc.accept(msg2) == "accepted"
        await svc.process(await store.claim())

        assert fallback_budgets == [5.0]
        assert read_urls_calls == [["https://example.org/doc"]]
        assert sent_payloads[-1]["url_context_status"] == "grounded"
        assert "哈基米 theme" in sent_payloads[-1]["url_context_findings"]
        assert "普通网页正文摘要" in sent_payloads[-1]["url_context_findings"]

        # Case 3: source safety gate rejects malicious X tweet -> unreadable & scrubbed.
        read_urls_calls.clear()
        block_source["reject"] = True
        monkeypatch.setattr(
            "hakimi.service.preview_links",
            lambda *_a, **_kw: _async_return([dict(rich_x_preview)]),
        )
        msg3 = msg1.model_copy(
            update={
                "event_id": "x-turn-3",
                "created_at": msg1.created_at + 20,
                "text": "看看 https://x.com/SicongJiang25/status/2134396218159878492",
            }
        )
        assert await svc.accept(msg3) == "accepted"
        await svc.process(await store.claim())

        assert read_urls_calls == []
        assert sent_payloads[-1]["url_context_status"] == "unreadable"
        assert "url_context_findings" not in sent_payloads[-1]
        assert "web_preview_untrusted" not in sent_payloads[-1]
        assert sent_images[-1] == []

        # Case 4: both fxtwitter & vxtwitter fail -> falls back gracefully to ai.read_urls.
        block_source["reject"] = False
        monkeypatch.setattr("hakimi.service.preview_links", lambda *_a, **_kw: _async_return([]))
        monkeypatch.setattr(
            "hakimi.service_turn_lookup.preview_links", lambda *_a, **_kw: _async_return([])
        )
        msg4 = msg1.model_copy(
            update={
                "event_id": "x-turn-4",
                "created_at": msg1.created_at + 30,
                "text": "看看 https://x.com/SicongJiang25/status/2134396218159878492",
            }
        )
        assert await svc.accept(msg4) == "accepted"
        await svc.process(await store.claim())
        assert read_urls_calls == [["https://x.com/SicongJiang25/status/2134396218159878492"]]
    finally:
        await svc.stop()


async def _async_return(value):
    return value
