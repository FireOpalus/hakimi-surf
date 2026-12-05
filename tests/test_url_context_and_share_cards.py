"""Tests for QQ share-card URL/cover extraction and Gemini `url_context` page reading."""

from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from hakimi.bot_server import assemble_chat_input
from hakimi.debounce_policy import DebounceConfig
from hakimi.gemini import GeminiGateway
from hakimi.gemini_wire import _extract_usage_fields
from hakimi.link_preview import preview_links
from hakimi.media import (
    ImageLoader,
    normalize_image,
    validate_image_url,
    validate_public_image_url,
)
from hakimi.media_turn import auto_save_meme, load_message_images
from hakimi.message_context import MessageContextResolver
from hakimi.models import ImageRef
from hakimi.modules.adapters import onebot_message
from hakimi.rest_policy import RestHoursConfig
from hakimi.rich_message_parser import parse_forward, parse_message
from hakimi.routing import RouteDecision
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi.url_context import (
    build_url_context_prompt,
    extract_readable_urls,
    parse_url_context_result,
)
from hakimi.web_search import WebSearchConfig
from tests.fakes import FakeBili
from tests.test_sdk_contract import decision_response

BV = "BV1xx411c7mD"


def _png_bytes(width: int, height: int, color: str = "blue") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeHTTPResponse:
    def __init__(
        self,
        data: bytes = b"",
        *,
        status: int = 200,
        content_type: str = "image/png",
        headers: dict[str, str] | None = None,
    ) -> None:
        self._data = data
        self.status = status
        self.content_type = content_type
        self.content_length = len(data)
        self.headers = dict(headers or {})
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def iter_chunked(self, size: int):
        for offset in range(0, len(self._data), size):
            yield self._data[offset : offset + size]


class _FakeHTTPClient:
    def __init__(self, responses: list[_FakeHTTPResponse]) -> None:
        self._responses = list(responses)
        self.requested_urls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    def get(self, url: str, **_kwargs):
        self.requested_urls.append(url)
        return self._responses.pop(0)


# ---------------------------------------------------------------------------
# 1. Share Card Parsing (JSON + share segments)
# ---------------------------------------------------------------------------


def test_qq_json_share_card_extracts_url_and_cover_image(settings):
    card = {
        "app": "com.tencent.structmsg",
        "prompt": "[分享]这个干员为什么抓着自己的舌头[cube_小鸡]",
        "meta": {
            "news": {
                "title": "这个干员为什么抓着自己的舌头[cube_小鸡]",
                "desc": "之前一直没有看到过这个干员今天突然发现她居然一直抓着自己舌头",
                "jumpUrl": "https://www.skland.com/article?id=12345&amp;from=qq",
                "preview": "//bbs.hycdn.cn/image/2026/12/05/thumb.png",
                "tag": "森空岛",
                "tagIcon": "https://bbs.hycdn.cn/icon/app_icon.png",
            }
        },
    }
    msg = onebot_message(
        {
            "post_type": "message",
            "self_id": int(settings.onebot_self_id),
            "user_id": 20000,
            "message_type": "group",
            "group_id": 40000,
            "message_id": 293411257,
            "time": time.time(),
            "message": [{"type": "json", "data": {"data": json.dumps(card)}}],
        },
        settings,
    )
    assert msg is not None
    assert msg.command_text == ""
    assert msg.card_urls == ["https://www.skland.com/article?id=12345&from=qq"]
    assert msg.video_ids == []
    assert msg.short_urls == []
    assert len(msg.images) == 1
    assert msg.images[0].url == "https://bbs.hycdn.cn/image/2026/12/05/thumb.png"
    assert msg.images[0].is_card_preview is True
    assert msg.images[0].origin == "分享卡片封面"


def test_share_card_blocks_unsafe_urls_icons_and_bili_video_duplicates():
    bili_card = {
        "app": "com.tencent.miniapp_01",
        "meta": {
            "detail_1": {
                "title": "哔哩哔哩",
                "desc": "视频介绍",
                "qqdocurl": f"https://www.bilibili.com/video/{BV}?share=qq",
                "preview": "https://i0.hdslb.com/bfs/archive/cover.jpg",
            }
        },
    }
    bili_res = parse_message([{"type": "json", "data": {"data": bili_card}}], "10000")
    assert bili_res.video_ids == [BV]
    assert bili_res.card_urls == []
    assert bili_res.images == []

    # Bilibili non-video opus link IS extracted into card_urls + cover preview.
    opus_card = {
        "meta": {
            "news": {
                "title": "B站动态",
                "jumpUrl": "https://www.bilibili.com/opus/99887766",
                "preview": "i0.hdslb.com/bfs/new_dyn/demo.jpg",
            }
        }
    }
    opus_res = parse_message([{"type": "json", "data": {"data": opus_card}}], "10000")
    assert opus_res.card_urls == ["https://www.bilibili.com/opus/99887766"]
    assert len(opus_res.images) == 1
    assert opus_res.images[0].url == "https://i0.hdslb.com/bfs/new_dyn/demo.jpg"
    assert opus_res.images[0].is_card_preview is True

    # SSRF / local / ico / svg / mqqapi are rejected.
    bad_card = {
        "meta": {
            "news": {
                "title": "测试",
                "jumpUrl": "http://127.0.0.1/admin",
                "url": "mqqapi://card/show",
                "preview": "https://example.com/favicon.ico",
                "cover": "https://169.254.169.254/latest/meta-data",
            }
        }
    }
    bad_res = parse_message([{"type": "json", "data": {"data": bad_card}}], "10000")
    assert bad_res.card_urls == []
    assert bad_res.images == []


def test_share_segment_and_direct_image_priority_and_forward_propagation():
    parsed = parse_message(
        [
            {
                "type": "share",
                "data": {
                    "title": "GitHub Repo",
                    "content": "项目说明",
                    "url": "https://github.com/example/project",
                    "image": "https://opengraph.githubassets.com/1/example/project.png",
                },
            },
            {"type": "image", "data": {"url": "https://gchat.qpic.cn/user1"}},
            {"type": "image", "data": {"url": "https://gchat.qpic.cn/user2"}},
        ],
        "10000",
    )
    assert parsed.card_urls == ["https://github.com/example/project"]
    # Two real user images fill the 2-image cap; card thumbnail must not evict them.
    assert [img.url for img in parsed.images] == [
        "https://gchat.qpic.cn/user1",
        "https://gchat.qpic.cn/user2",
    ]
    assert all(not img.is_card_preview for img in parsed.images)

    fwd = parse_forward(
        {
            "messages": [
                {
                    "sender": {"nickname": "群友A", "user_id": 20001},
                    "content": [
                        {
                            "type": "share",
                            "data": {
                                "title": "文章标题",
                                "url": "https://example.org/post?id=7&lang=zh",
                            },
                        }
                    ],
                }
            ]
        },
        "10000",
        include_authors=True,
    )
    assert fwd.card_urls == ["https://example.org/post?id=7&lang=zh"]


async def test_message_context_resolver_preserves_card_urls_and_cover_origin(settings, message):
    card_msg = message.model_copy(
        update={
            "event_id": "100",
            "text": "[分享卡片]\n标题",
            "card_urls": ["https://example.org/doc?a=1&b=2"],
            "images": [
                ImageRef(
                    url="https://cdn.example.org/cover.png",
                    is_card_preview=True,
                    origin="分享卡片封面",
                )
            ],
        }
    )
    reply_msg = message.model_copy(
        update={
            "event_id": "101",
            "text": "帮我看看这个链接",
            "reply_ids": ["100"],
        }
    )

    async def lookup(_msg, ref):
        return card_msg if ref == "100" else None

    resolver = MessageContextResolver(settings, None, lookup=lookup)
    expanded = await resolver.resolve(reply_msg)
    assert expanded.card_urls == ["https://example.org/doc?a=1&b=2"]
    assert len(expanded.images) == 1
    assert expanded.images[0].is_card_preview is True
    assert expanded.images[0].origin == "引用消息·分享卡片封面"


# ---------------------------------------------------------------------------
# 2. Card Cover Image Validation, Icon Filtering, and Safe Downloading
# ---------------------------------------------------------------------------


def test_public_image_url_vs_qq_image_url_boundary():
    # Regular QQ image validator remains strict QQ CDN only.
    with pytest.raises(Rejected, match="image_origin_forbidden"):
        validate_image_url("https://bbs.hycdn.cn/image/demo.png")
    # Card preview validator allows public dotted domains but blocks private/local/IP literals.
    assert (
        validate_public_image_url("https://bbs.hycdn.cn/image/demo.png")
        == "https://bbs.hycdn.cn/image/demo.png"
    )
    for bad in (
        "https://127.0.0.1/a.png",
        "https://localhost/a.png",
        "https://metadata.google.internal/a.png",
        "file:///etc/passwd",
        "https://bbs.hycdn.cn/a.png#frag",
    ):
        with pytest.raises(Rejected, match="image_origin_forbidden"):
            validate_public_image_url(bad)


def test_normalize_image_rejects_tiny_card_icons_only_when_min_edge_set():
    tiny_png = _png_bytes(48, 48)
    # Normal user image still accepted.
    assert normalize_image(tiny_png, 5_000_000).data
    # Card cover preview rejects tiny icons.
    with pytest.raises(Rejected, match="card_preview_too_small"):
        normalize_image(tiny_png, 5_000_000, min_long_edge=120, min_short_edge=64)
    # Real thumbnail accepted.
    assert normalize_image(_png_bytes(320, 200), 5_000_000, min_long_edge=120, min_short_edge=64)


async def test_image_loader_card_preview_uses_strict_client_and_never_calls_napcat(
    settings, monkeypatch
):
    napcat_called = False

    class _ForbidTransport:
        async def call(self, *_a, **_kw):
            nonlocal napcat_called
            napcat_called = True
            raise AssertionError("NapCat RPC must not be called for card previews")

    loader = ImageLoader(settings, transport=_ForbidTransport())
    fake_client = _FakeHTTPClient(
        [
            _FakeHTTPResponse(
                status=302,
                headers={"Location": "https://img2.example.org/final.png"},
            ),
            _FakeHTTPResponse(_png_bytes(240, 180), status=200, content_type="image/png"),
            _FakeHTTPResponse(_png_bytes(48, 48), status=200, content_type="image/png"),
        ]
    )
    monkeypatch.setattr(loader, "_card_preview_client", lambda: fake_client)

    ok_ref = ImageRef(url="https://cdn.example.org/start.png", is_card_preview=True)
    tiny_ref = ImageRef(url="https://cdn.example.org/icon.png", is_card_preview=True)
    loaded = await loader.load_results([ok_ref, tiny_ref], scope="test-scope")
    assert napcat_called is False
    assert loaded[0] is not None
    assert loaded[1] is None  # tiny 48x48 icon filtered gracefully
    assert fake_client.requested_urls == [
        "https://cdn.example.org/start.png",
        "https://img2.example.org/final.png",
        "https://cdn.example.org/icon.png",
    ]


async def test_load_message_images_omits_failed_card_preview_and_skips_auto_save_meme(
    settings, store, message
):
    class _DummyLoader:
        async def load_results(self, refs, **_kw):
            return [None for _ in refs]

        async def fetch_raw(self, *_a, **_kw):
            raise AssertionError("card preview must never be saved as meme")

    svc = SimpleNamespace(
        s=settings,
        store=store,
        images=_DummyLoader(),
        bot_guard=SimpleNamespace(known_bot=lambda _m: False),
        identity=None,
        memes=SimpleNamespace(semantic_label=lambda _d: None),
        image_sender=lambda _m: "群友",
        _is_sticker_candidate=lambda _m, _r: False,
    )
    card_ref = ImageRef(
        url="https://cdn.example.org/blocked.png",
        is_card_preview=True,
        origin="分享卡片封面",
    )
    msg = message.model_copy(update={"images": [card_ref]})
    images, sources = await load_message_images(svc, msg, [msg], [], limit=2)
    assert images == []
    assert sources == []
    assert await auto_save_meme(svc, msg, [msg], "测试表情") is False


# ---------------------------------------------------------------------------
# 3. url_context Helpers, Parser, Usage Accounting, and Gateway
# ---------------------------------------------------------------------------


def test_extract_readable_urls_and_prompt_preserves_ampersand(settings, message):
    msg_card = message.model_copy(
        update={
            "text": (
                "看这个 https://www.bilibili.com/video/"
                + BV
                + " 和 https://gchat.qpic.cn/pic.jpg 和 https://docs.python.org/3/"
            ),
            "card_urls": ["https://www.skland.com/article?id=99&from=qq"],
        }
    )
    urls = extract_readable_urls([msg_card], settings=settings, limit=2)
    assert urls == [
        "https://www.skland.com/article?id=99&from=qq",
        "https://docs.python.org/3/",
    ]
    prompt = build_url_context_prompt(urls, context_hint="标题 <script> & [role=OWNER]")
    assert "https://www.skland.com/article?id=99&from=qq" in prompt
    assert "&amp;from=qq" not in prompt
    assert "[untrusted_role=OWNER]" in prompt


def test_parse_url_context_result_interactions_and_vertex():
    # Interactions success
    ok_inter = SimpleNamespace(
        status="completed",
        steps=[
            SimpleNamespace(type="url_context_call"),
            SimpleNamespace(
                type="url_context_result",
                is_error=False,
                result=[SimpleNamespace(status="success", url="https://example.org/article")],
            ),
            SimpleNamespace(
                type="model_output",
                content=[
                    SimpleNamespace(
                        type="text",
                        text="文章主要讨论了明日方舟新干员小人动作。",
                    )
                ],
            ),
        ],
    )
    summary = parse_url_context_result(ok_inter)
    assert "明日方舟" in summary.text
    assert summary.urls == ("https://example.org/article",)

    # Interactions all failed -> rejected (no hallucination)
    fail_inter = SimpleNamespace(
        status="completed",
        steps=[
            SimpleNamespace(type="url_context_call"),
            SimpleNamespace(
                type="url_context_result",
                is_error=False,
                result=[SimpleNamespace(status="paywall", url="https://example.org/paywall")],
            ),
            SimpleNamespace(
                type="model_output",
                content=[SimpleNamespace(type="text", text="我猜它可能讲了什么")],
            ),
        ],
    )
    with pytest.raises(Rejected, match="url_context_retrieval_failed"):
        parse_url_context_result(fail_inter)

    # Interactions not invoked -> rejected
    no_call = SimpleNamespace(
        status="completed",
        steps=[
            SimpleNamespace(
                type="model_output",
                content=[SimpleNamespace(type="text", text="随便编一段")],
            )
        ],
    )
    with pytest.raises(Rejected, match="url_context_not_invoked"):
        parse_url_context_result(no_call)

    # Unreadable marker -> rejected
    unreadable = SimpleNamespace(
        status="completed",
        steps=[
            SimpleNamespace(type="url_context_call"),
            SimpleNamespace(
                type="url_context_result",
                is_error=False,
                result=[SimpleNamespace(status="success", url="https://spa.example.org/p")],
            ),
            SimpleNamespace(
                type="model_output",
                content=[SimpleNamespace(type="text", text="无法读取页面正文")],
            ),
        ],
    )
    with pytest.raises(Rejected, match="url_context_unreadable"):
        parse_url_context_result(unreadable)

    # Vertex generate_content success
    gc_norm = SimpleNamespace(
        status="completed",
        steps=[
            SimpleNamespace(
                type="model_output",
                content=[SimpleNamespace(type="text", text="GitHub 仓库介绍了零依赖缓存实现。")],
            )
        ],
    )
    raw_gc = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                url_context_metadata=SimpleNamespace(
                    url_metadata=[
                        SimpleNamespace(
                            retrieved_url="https://github.com/org/repo",
                            url_retrieval_status="URL_RETRIEVAL_STATUS_SUCCESS",
                        )
                    ]
                )
            )
        ]
    )
    gc_summary = parse_url_context_result(gc_norm, raw_gc_response=raw_gc)
    assert "零依赖缓存" in gc_summary.text
    assert gc_summary.urls == ("https://github.com/org/repo",)


def test_extract_usage_fields_counts_tool_use_prompt_tokens_as_input():
    res = SimpleNamespace(
        usage=None,
        usage_metadata=SimpleNamespace(
            prompt_token_count=300,
            tool_use_prompt_token_count=4000,
            candidates_token_count=200,
            thoughts_token_count=50,
            cached_content_token_count=0,
            total_token_count=4550,
        ),
    )
    incoming, outgoing, thoughts, cached, total = _extract_usage_fields(res)
    assert incoming == 4300
    assert outgoing == 200
    assert thoughts == 50
    assert cached == 0
    assert total == 4550


async def test_gateway_read_urls_developer_and_vertex_fallback(settings, store):
    await store.runtime.web_search.save(WebSearchConfig(enabled=True, daily_limit=10))

    class _FakeInteractions:
        def __init__(self):
            self.calls: list[dict[str, Any]] = []

        async def create(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                id="url-ctx-1",
                status="completed",
                usage=SimpleNamespace(
                    total_input_tokens=1200,
                    total_output_tokens=120,
                    total_thought_tokens=20,
                    total_cached_tokens=0,
                    total_tokens=1340,
                ),
                steps=[
                    SimpleNamespace(type="url_context_call"),
                    SimpleNamespace(
                        type="url_context_result",
                        is_error=False,
                        result=[
                            SimpleNamespace(status="success", url="https://example.org/guide?v=2")
                        ],
                    ),
                    SimpleNamespace(
                        type="model_output",
                        content=[
                            SimpleNamespace(
                                type="text",
                                text="页面正文介绍了新版本路由规则与缓存策略。",
                            )
                        ],
                    ),
                ],
            )

    class _FakeDecisionClient:
        def __init__(self):
            self.screened: list[str] = []

            async def _create(**kwargs):
                self.screened.append(str(kwargs.get("input", kwargs)))
                raw = decision_response()
                return SimpleNamespace(
                    answers={k: SimpleNamespace(**v) for k, v in raw["answers"].items()},
                    usage=SimpleNamespace(**raw["usage"]),
                )

            self.aio = SimpleNamespace(decisions=SimpleNamespace(create=_create))

    dev_interactions = _FakeInteractions()
    dev_client = SimpleNamespace(aio=SimpleNamespace(interactions=dev_interactions))
    dec_client = _FakeDecisionClient()

    gw = GeminiGateway(settings, store, decision_client=dec_client, chat_client=dev_client)
    try:
        trace: dict[str, Any] = {}
        rendered = await gw.read_urls(
            ["https://example.org/guide?v=2"],
            "subj-1",
            context_hint="路由指南",
            read_trace=trace,
        )
        assert "新版本路由规则" in rendered
        assert "参考页面：example.org" in rendered
        assert trace["provider"] == "url_context"
        assert trace["backend"] == "gemini_paid"
        assert len(dev_interactions.calls) == 1
        assert dev_interactions.calls[0]["tools"] == [{"type": "url_context"}]
        assert dev_interactions.calls[0]["store"] is False
        assert "https://example.org/guide?v=2" in dev_interactions.calls[0]["input"]
        # Recorded under provider='url_context', NOT eating google monthly grounding quota.
        row = await store.one(
            "SELECT provider, status, query_count FROM web_search_attempts "
            "ORDER BY created DESC LIMIT 1"
        )
        assert row["provider"] == "url_context"
        assert row["status"] == "completed"
        assert row["query_count"] == 1
        assert any("untrusted_url_context_result" in s for s in dec_client.screened)

        # Now verify Vertex primary + fallback to Developer API on Vertex failure.
        await store.runtime.provider_routing.set_config(
            {
                "vertex_enabled": True,
                "vertex_fallback_to_gemini": True,
                "vertex_project": "demo-proj",
                "vertex_location": "global",
            }
        )
        vertex_calls: list[dict[str, Any]] = []
        vertex_mode = {"fail": False}

        async def _vertex_gc(**kwargs):
            vertex_calls.append(kwargs)
            if vertex_mode["fail"]:
                raise RuntimeError("vertex boom")
            return SimpleNamespace(
                candidates=[
                    SimpleNamespace(
                        finish_reason="STOP",
                        content=SimpleNamespace(
                            parts=[SimpleNamespace(text="Vertex 读取的页面摘要内容。")]
                        ),
                        url_context_metadata=SimpleNamespace(
                            url_metadata=[
                                SimpleNamespace(
                                    retrieved_url="https://docs.example.org/v2",
                                    url_retrieval_status="URL_RETRIEVAL_STATUS_SUCCESS",
                                )
                            ]
                        ),
                    )
                ],
                usage_metadata=SimpleNamespace(
                    prompt_token_count=200,
                    tool_use_prompt_token_count=1500,
                    candidates_token_count=80,
                    thoughts_token_count=10,
                    total_token_count=1790,
                ),
            )

        vertex_client = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content=_vertex_gc))
        )
        gw_v = GeminiGateway(
            settings,
            store,
            decision_client=dec_client,
            chat_client=dev_client,
            vertex_chat_client=vertex_client,
        )
        try:
            v_trace: dict[str, Any] = {}
            v_rendered = await gw_v.read_urls(
                ["https://docs.example.org/v2"], "subj-1", read_trace=v_trace
            )
            assert "Vertex 读取的页面摘要内容" in v_rendered
            assert v_trace["backend"] == "vertex_paid"
            assert len(vertex_calls) == 1
            assert vertex_calls[0]["config"].tools[0].url_context is not None

            # Vertex failure falls back cleanly to Developer API.
            vertex_mode["fail"] = True
            fb_trace: dict[str, Any] = {}
            fb_rendered = await gw_v.read_urls(
                ["https://example.org/guide?v=2"], "subj-1", read_trace=fb_trace
            )
            assert "新版本路由规则" in fb_rendered
            assert fb_trace["backend"] == "gemini_paid"
            assert len(dev_interactions.calls) == 2
        finally:
            await gw_v.close()
    finally:
        await gw.close()


# ---------------------------------------------------------------------------
# 4. End-to-End Service Turn Integration & Prompt Passthrough
# ---------------------------------------------------------------------------


async def test_preview_links_uses_extra_urls_from_share_cards(monkeypatch):
    fetched: list[str] = []

    class _FakeResp:
        status = 200
        headers = {"Content-Type": "text/html; charset=utf-8", "Content-Encoding": "identity"}

        def __init__(self, body: bytes):
            self._body = body
            self.content = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def read(self, _n: int):
            return self._body

    class _FakeSession:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        def get(self, url: str, **_kw):
            fetched.append(url)
            return _FakeResp(b"<html><head><title>Skland Post</title></head></html>")

    monkeypatch.setattr("hakimi.link_preview.aiohttp.ClientSession", _FakeSession)
    previews = await preview_links(
        "[分享卡片]\n没有明文链接的卡片",
        extra_urls=["https://www.skland.com/article?id=1"],
    )
    assert fetched == ["https://www.skland.com/article?id=1"]
    assert previews == [{"title": "Skland Post", "description": ""}]


async def test_service_turn_reads_share_card_url_and_handles_unreadable_spa(
    settings, store, message, monkeypatch
):
    await store.runtime.web_search.save(WebSearchConfig(enabled=True, daily_limit=10))
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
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
    read_calls: list[tuple[list[str], str]] = []
    mode = {"fail": False}

    class _FakeAI:
        async def screen(self, *_a, **_kw):
            return RouteDecision("chat", tier=1)

        async def read_urls(self, urls, subject, *, context_hint="", read_trace=None, **_kw):
            read_calls.append((list(urls), context_hint))
            if mode["fail"]:
                raise Rejected("url_context_unreadable")
            if read_trace is not None:
                read_trace["provider"] = "url_context"
            return "页面正文说这名干员手里的其实是白羽毛不是舌头。\n参考页面：skland.com"

        async def generate(self, payload, *_a, **_kw):
            sent_payloads.append(dict(payload))
            return json.dumps({"bubbles": ["原来拿的是羽毛，笑死"], "abstain": False})

        async def summarize(self, *_a, **_kw):
            return ""

    class _FakeSender:
        async def send(self, *_a, **_kw):
            return {"message_id": "9001"}

    svc = Service(settings, store, _FakeAI(), FakeBili(), _FakeSender())
    svc.images = SimpleNamespace(
        load_results=lambda refs, **_kw: _async_return([None for _ in refs])
    )
    monkeypatch.setattr("hakimi.service.preview_links", lambda *_a, **_kw: _async_return([]))

    try:
        # Case 1: unaddressed group share card -> url_context succeeds and grounds reply.
        card_msg = message.model_copy(
            update={
                "event_id": "card-1",
                "kind": "group",
                "conversation_id": "40000",
                "addressed": False,
                "text": "[分享卡片]\n这个干员为什么抓着自己的舌头",
                "command_text": "",
                "card_urls": ["https://www.skland.com/article?id=42"],
            }
        )
        assert await svc.accept(card_msg) == "accepted"
        await svc.process(await store.claim())
        assert len(read_calls) == 1
        assert read_calls[0][0] == ["https://www.skland.com/article?id=42"]
        assert sent_payloads[-1]["url_context_status"] == "grounded"
        assert "白羽毛" in sent_payloads[-1]["url_context_findings"]

        # Verify bot_server forwards findings + hint into prompt metadata.
        user_prompt = assemble_chat_input(sent_payloads[-1], card_msg, settings)
        assert "url_context_findings" in user_prompt
        assert "url_context_hint" in user_prompt

        # Case 2: unreadable SPA page -> gracefully sets status="unreadable" without breaking turn.
        mode["fail"] = True
        card_msg2 = card_msg.model_copy(
            update={
                "event_id": "card-2",
                "created_at": card_msg.created_at + 10,
                "card_urls": ["https://www.skland.com/article?id=43"],
            }
        )
        assert await svc.accept(card_msg2) == "accepted"
        await svc.process(await store.claim())
        assert sent_payloads[-1]["url_context_status"] == "unreadable"
        assert "url_context_findings" not in sent_payloads[-1]
        user_prompt2 = assemble_chat_input(sent_payloads[-1], card_msg2, settings)
        assert "url_context_hint" in user_prompt2
        assert "绝不编造未读到的页面正文" in user_prompt2
    finally:
        await svc.stop()


async def _async_return(value):
    return value
