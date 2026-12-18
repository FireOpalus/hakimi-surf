"""Tests for Gemini 4 `cache_control` wiring and `cache_write_enabled` propagation."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from hakimi.gemini import GeminiGateway, GenerateRequest
from hakimi.gemini_generate import _prepare_generation
from hakimi.generation_policy import Scenario
from hakimi.routing import RouteDecision
from hakimi.thinking_policy import ThinkingScene
from hakimi.web_search import WebSearchConfig
from tests.test_controls_search_v110 import grounded_response
from tests.test_provider_routing_and_vertex import _client_pair, _close_clients
from tests.test_sdk_contract import decision_response, interaction_response
from tests.test_sdk_contract import sdk_pair as sdk_pair


def _chat_json(text: str = "你好喵。") -> str:
    return json.dumps(
        {
            "abstain": False,
            "bubbles": [text],
            "anchor": {},
            "sticker": {},
            "image_digest": None,
        },
        ensure_ascii=False,
    )


def _gc_json_response(text: str, *, url_retrieved: str | None = None) -> dict[str, Any]:
    candidate: dict[str, Any] = {
        "content": {"role": "model", "parts": [{"text": text}]},
        "finishReason": "STOP",
    }
    if url_retrieved is not None:
        candidate["urlContextMetadata"] = {
            "urlMetadata": [
                {
                    "retrievedUrl": url_retrieved,
                    "urlRetrievalStatus": "URL_RETRIEVAL_STATUS_SUCCESS",
                }
            ]
        }
    return {
        "candidates": [candidate],
        "usageMetadata": {
            "promptTokenCount": 120,
            "candidatesTokenCount": 30,
            "thoughtsTokenCount": 10,
            "totalTokenCount": 160,
        },
    }


def _gc_stream_response(text: str) -> httpx.Response:
    chunk = _gc_json_response(text)
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n",
    )


def _url_context_interaction_response(url: str) -> dict[str, Any]:
    data = interaction_response()
    data["steps"] = [
        {"type": "url_context_call", "id": "u1", "arguments": {"urls": [url]}},
        {
            "type": "url_context_result",
            "call_id": "u1",
            "is_error": False,
            "result": [{"status": "success", "url": url}],
        },
        {
            "type": "model_output",
            "content": [{"type": "text", "text": "页面介绍了 Gemini 4 缓存写入控制参数。"}],
        },
    ]
    return data


def _install_call_spy(gw: GeminiGateway) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []
    orig_call = gw._call

    async def spy_call(*args: Any, **kwargs: Any) -> Any:
        recorded.append(
            {
                "subject": args[0],
                "budget_lane": args[1],
                "model_lane": args[2],
                "provider": kwargs.get("provider", "gemini_paid"),
                "audit_stage": kwargs.get("audit_stage", "generation"),
                "work_kind": kwargs.get("work_kind"),
                "has_cache_write_enabled": "cache_write_enabled" in kwargs,
                "cache_write_enabled": kwargs.get("cache_write_enabled", True),
            }
        )
        return await orig_call(*args, **kwargs)

    gw._call = spy_call  # type: ignore[method-assign]
    return recorded


def _register_custom_scenes(settings: Any) -> None:
    for key, label in (
        ("screen.watch", "桌面陪伴观察"),
        ("voice.companion", "实时语音陪伴"),
        ("mc.play", "Minecraft 自主决策"),
        ("song.audition", "翻唱试听盲选"),
        ("song.sections", "歌曲段落分析"),
    ):
        settings._thinking_scenes[key] = ThinkingScene(key, label)


# ---------------------------------------------------------------------------
# 1. Stateful production chat keeps cache writes ON
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", [Scenario.FAST_CHAT, Scenario.OWNER_PRIVATE])
async def test_stateful_chat_keeps_cache_writes_enabled_across_dev_vertex_interactions_and_gc(
    settings, store, message, scenario
):
    dev_requests: list[tuple[str, dict[str, Any]]] = []
    vertex_requests: list[tuple[str, dict[str, Any]]] = []

    def dev_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        dev_requests.append((request.url.path, body))
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        return httpx.Response(200, json=interaction_response())

    def vertex_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        vertex_requests.append((request.url.path, body))
        if "streamGenerateContent" in request.url.path:
            return _gc_stream_response(_chat_json())
        if "generateContent" in request.url.path:
            return httpx.Response(200, json=_gc_json_response(_chat_json()))
        return httpx.Response(200, json=interaction_response())

    dev_clients, dev_transports = _client_pair(dev_handler, vertex=False)
    v_client, v_clients, v_transports = _client_pair(vertex_handler, vertex=True)
    gw = GeminiGateway(
        settings,
        store,
        dev_clients[0],
        dev_clients[1],
        vertex_chat_client=v_client,
    )
    spy = _install_call_spy(gw)
    try:
        # 1) Developer Interactions
        await gw.generate(
            {"current_message": "今天心情怎么样"},
            "sub-dev-chat",
            scenario=scenario,
            message=message,
        )
        dev_gen = [b for p, b in dev_requests if p.endswith("interactions")]
        assert len(dev_gen) == 1
        assert dev_gen[0]["store"] is True
        assert "cache_control" not in dev_gen[0]
        gen_calls = [c for c in spy if c["audit_stage"] == "generation"]
        assert gen_calls[-1]["cache_write_enabled"] is True

        # 2) Vertex Interactions
        await gw.routing.set_config(
            {
                **gw.routing.config.model_dump(mode="json"),
                "vertex_enabled": True,
                "vertex_protocol": "interactions",
            }
        )
        await gw.generate(
            {"current_message": "继续聊聊"},
            "sub-vtx-inter",
            scenario=scenario,
            message=message,
        )
        vtx_inter = [b for p, b in vertex_requests if p.endswith("interactions")]
        assert len(vtx_inter) == 1
        assert vtx_inter[0]["store"] is True
        assert "cache_control" not in vtx_inter[0]
        gen_calls = [c for c in spy if c["audit_stage"] == "generation"]
        assert gen_calls[-1]["provider"] == "vertex_paid"
        assert gen_calls[-1]["cache_write_enabled"] is True

        # 3) Vertex GenerateContent (streaming) — must not pass cache_control or crash
        await gw.routing.set_config(
            {
                **gw.routing.config.model_dump(mode="json"),
                "vertex_enabled": True,
                "vertex_protocol": "generate_content",
            }
        )
        await gw.generate(
            {"current_message": "再来一句"},
            "sub-vtx-gc",
            scenario=scenario,
            message=message,
        )
        vtx_gc = [b for p, b in vertex_requests if "GenerateContent" in p]
        assert len(vtx_gc) == 1
        assert "cacheControl" not in vtx_gc[0]
        assert "cache_control" not in vtx_gc[0]
        gen_calls = [c for c in spy if c["audit_stage"] == "generation"]
        assert gen_calls[-1]["provider"] == "vertex_paid"
        assert gen_calls[-1]["cache_write_enabled"] is True
    finally:
        await gw.close()
        await _close_clients([*dev_clients, *v_clients], [*dev_transports, *v_transports])


# ---------------------------------------------------------------------------
# 2. Stateless / one-shot scenarios disable cache writes on Developer Interactions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name",
    [
        "world_plan",
        "social_speak_group",
        "social_speak_owner",
        "bilibili_summary",
        "bili_learning",
        "bili_selection",
        "memory_compression",
        "memory_archive_flex",
        "daily_diary",
        "owner_digest",
        "owner_companion",
        "admin_sandbox_audit",
        "route_sandbox_mode",
        "chat_without_message",
        "chat_store_disabled",
        "screen_watch",
        "voice_companion",
        "plugin_mc_play",
        "plugin_song_audition",
        "plugin_song_sections",
    ],
)
async def test_stateless_scenarios_disable_cache_writes_on_interactions_and_call_spec(
    settings, store, message, sdk_pair, case_name
):
    group_msg = message.model_copy(
        update={"kind": "group", "conversation_id": "40000", "user_id": "30000"}
    )
    owner_msg = message.model_copy(
        update={"kind": "private", "conversation_id": "20000", "user_id": "20000"}
    )
    if case_name == "chat_store_disabled":
        settings.interaction_store_enabled = False
    if case_name in {
        "screen_watch",
        "voice_companion",
        "plugin_mc_play",
        "plugin_song_audition",
        "plugin_song_sections",
    }:
        _register_custom_scenes(settings)

    requests: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        return httpx.Response(200, json=interaction_response())

    gw = GeminiGateway(settings, store, *sdk_pair(handler))
    spy = _install_call_spy(gw)
    try:
        kwargs: dict[str, Any]
        payload: dict[str, Any] = {"current_message": "测试一次性任务"}
        if case_name == "world_plan":
            payload = {"local_time": "2027-01-15 10:00"}
            kwargs = {"budget_lane": "proactive", "life_plan": True}
        elif case_name == "social_speak_group":
            payload = {"current_message": "主动搭话", "session_enabled": False}
            kwargs = {
                "scenario": Scenario.FAST_CHAT,
                "message": group_msg,
                "budget_lane": "proactive",
            }
        elif case_name == "social_speak_owner":
            payload = {"current_message": "主人早安", "session_enabled": False}
            kwargs = {
                "scenario": Scenario.OWNER_PRIVATE,
                "message": owner_msg,
                "budget_lane": "proactive",
            }
        elif case_name == "bilibili_summary":
            payload = {"task": "summarize_public_metadata", "material_scope": "metadata_only"}
            kwargs = {"summary": True, "budget_lane": "chat", "message": owner_msg}
        elif case_name == "bili_learning":
            payload = {"task": "patrol_note", "material_scope": "metadata_only"}
            kwargs = {"scenario": Scenario.BILI_LEARNING, "budget_lane": "patrol"}
        elif case_name == "bili_selection":
            payload = {"candidates": [{"bvid": "BV1xx411c7mD"}]}
            kwargs = {"scenario": Scenario.BILI_SELECTION, "budget_lane": "patrol"}
        elif case_name == "memory_compression":
            payload = {"rolling_summary": "旧摘要", "recent_messages": []}
            kwargs = {"scenario": Scenario.MEMORY_COMPRESSION, "budget_lane": "memory"}
        elif case_name == "memory_archive_flex":
            payload = {"rolling_summary": "归档摘要", "recent_messages": []}
            kwargs = {
                "scenario": Scenario.MEMORY_COMPRESSION,
                "budget_lane": "memory",
                "memory_archive": True,
                "allow_flex": True,
            }
        elif case_name == "daily_diary":
            payload = {"public_data": "今日巡逻日记"}
            kwargs = {"scenario": Scenario.DAILY_DIARY, "budget_lane": "patrol"}
        elif case_name == "owner_digest":
            payload = {"public_data": "今日小报"}
            kwargs = {
                "scenario": Scenario.OWNER_DIGEST,
                "message": owner_msg,
                "budget_lane": "proactive",
            }
        elif case_name == "owner_companion":
            payload = {"public_data": "晚安问候"}
            kwargs = {
                "scenario": Scenario.OWNER_COMPANION,
                "message": owner_msg,
                "budget_lane": "proactive",
            }
        elif case_name == "admin_sandbox_audit":
            kwargs = {
                "scenario": Scenario.FAST_CHAT,
                "message": owner_msg,
                "budget_lane": "admin",
                "audit_source": "sandbox",
            }
        elif case_name == "route_sandbox_mode":
            kwargs = {
                "scenario": Scenario.FAST_CHAT,
                "message": owner_msg,
                "route": RouteDecision("chat", tier=1, sandbox_mode=True),
            }
        elif case_name == "chat_without_message":
            kwargs = {"scenario": Scenario.FAST_CHAT, "message": None}
        elif case_name == "chat_store_disabled":
            kwargs = {"scenario": Scenario.FAST_CHAT, "message": owner_msg}
        elif case_name == "screen_watch":
            payload = {"event_kind": "screen_watch", "window_title": "VS Code"}
            kwargs = {
                "scenario": "screen.watch",
                "message": owner_msg,
                "budget_lane": "proactive",
            }
        elif case_name == "voice_companion":
            payload = {"event_kind": "voice_turn", "transcript": "哈基米在吗"}
            kwargs = {
                "scenario": "voice.companion",
                "message": owner_msg,
                "budget_lane": "proactive",
            }
        elif case_name == "plugin_mc_play":
            payload = {"plugin_id": "minecraft", "state": {"hp": 20}}
            kwargs = {
                "scenario": "mc.play",
                "budget_lane": "proactive",
                "plugin_instruction": "输出下一步 MC 行动 JSON。",
                "response_schema": {
                    "type": "object",
                    "properties": {"action": {"type": "string"}},
                    "required": ["action"],
                },
            }
        elif case_name == "plugin_song_audition":
            payload = {"plugin_id": "song_studio", "candidates": ["a", "b"]}
            kwargs = {
                "scenario": "song.audition",
                "budget_lane": "proactive",
                "plugin_instruction": "比较两个翻唱版本并选出更自然的一版。",
            }
        elif case_name == "plugin_song_sections":
            payload = {"plugin_id": "song_studio", "lyrics": "la la la"}
            kwargs = {
                "scenario": "song.sections",
                "budget_lane": "proactive",
                "response_schema": {
                    "type": "object",
                    "properties": {"chorus_start_sec": {"type": "number"}},
                    "required": ["chorus_start_sec"],
                },
            }
        else:  # pragma: no cover
            raise AssertionError(f"Unhandled case: {case_name}")

        req = GenerateRequest(payload=payload, subject=f"sub-{case_name}", **kwargs)
        prepared = _prepare_generation(gw, req)
        assert prepared.stateful_chat is False
        assert prepared.cache_write_enabled is False

        await gw.generate(payload, f"sub-{case_name}", **kwargs)

        inter_bodies = [b for p, b in requests if p.endswith("interactions")]
        assert len(inter_bodies) == 1
        assert inter_bodies[0]["store"] is False
        assert inter_bodies[0]["cache_control"] == {"mode": "off"}
        if case_name == "memory_archive_flex":
            assert inter_bodies[0]["service_tier"] == "flex"

        gen_calls = [c for c in spy if c["audit_stage"] == "generation"]
        assert len(gen_calls) == 1
        assert gen_calls[0]["has_cache_write_enabled"] is True
        assert gen_calls[0]["cache_write_enabled"] is False
    finally:
        await gw.close()


# ---------------------------------------------------------------------------
# 3. Vertex Interactions vs Vertex GenerateContent for stateless calls (real SDK)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name",
    ["life_plan", "daily_diary", "social_speak_stream", "plugin_mc_play"],
)
async def test_vertex_interactions_vs_vertex_generate_content_stateless_cache_control(
    settings, store, message, case_name
):
    if case_name == "plugin_mc_play":
        _register_custom_scenes(settings)

    vertex_requests: list[tuple[str, dict[str, Any]]] = []

    def dev_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        return httpx.Response(200, json=interaction_response())

    def vertex_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        vertex_requests.append((request.url.path, body))
        if "streamGenerateContent" in request.url.path:
            return _gc_stream_response(_chat_json())
        if "generateContent" in request.url.path:
            return httpx.Response(200, json=_gc_json_response("ok"))
        return httpx.Response(200, json=interaction_response())

    dev_clients, dev_transports = _client_pair(dev_handler, vertex=False)
    v_client, v_clients, v_transports = _client_pair(vertex_handler, vertex=True)
    gw = GeminiGateway(
        settings,
        store,
        dev_clients[0],
        dev_clients[1],
        vertex_chat_client=v_client,
    )
    spy = _install_call_spy(gw)
    try:
        if case_name == "life_plan":
            payload: dict[str, Any] = {"local_time": "2027-01-15 11:00"}
            kwargs: dict[str, Any] = {"budget_lane": "proactive", "life_plan": True}
        elif case_name == "daily_diary":
            payload = {"public_data": "日记"}
            kwargs = {"scenario": Scenario.DAILY_DIARY, "budget_lane": "patrol"}
        elif case_name == "social_speak_stream":
            payload = {"current_message": "主动发消息", "session_enabled": False}
            kwargs = {
                "scenario": Scenario.OWNER_PRIVATE,
                "message": message,
                "budget_lane": "proactive",
            }
        else:
            payload = {"plugin_id": "minecraft", "state": {"hp": 20}}
            kwargs = {
                "scenario": "mc.play",
                "budget_lane": "proactive",
                "plugin_instruction": "输出动作",
            }

        # (a) Vertex Interactions: Gemini Enterprise Agent Platform rejects cache_control
        #     with HTTP 400, so omit cache_control and keep conservative cache_write_enabled=True.
        await gw.routing.set_config(
            {
                **gw.routing.config.model_dump(mode="json"),
                "vertex_enabled": True,
                "vertex_protocol": "interactions",
            }
        )
        await gw.generate(payload, f"sub-vtx-inter-{case_name}", **kwargs)
        inter_bodies = [b for p, b in vertex_requests if p.endswith("interactions")]
        assert len(inter_bodies) == 1
        assert inter_bodies[0]["store"] is False
        assert "cache_control" not in inter_bodies[0]
        gen_calls = [c for c in spy if c["audit_stage"] == "generation"]
        assert gen_calls[-1]["provider"] == "vertex_paid"
        assert gen_calls[-1]["cache_write_enabled"] is True

        # (b) Vertex GenerateContent: real SDK omits cache_control (no ValueError from
        #     _GenerateContentConfig_to_vertex), and CallSpec keeps cache_write_enabled=True
        #     so reservation/billing stay conservative.
        await gw.routing.set_config(
            {
                **gw.routing.config.model_dump(mode="json"),
                "vertex_enabled": True,
                "vertex_protocol": "generate_content",
            }
        )
        await gw.generate(payload, f"sub-vtx-gc-{case_name}", **kwargs)
        gc_bodies = [b for p, b in vertex_requests if "generatecontent" in p.lower()]
        assert len(gc_bodies) == 1
        assert "cacheControl" not in gc_bodies[0]
        assert "cache_control" not in gc_bodies[0]
        gen_calls = [c for c in spy if c["audit_stage"] == "generation"]
        assert gen_calls[-1]["provider"] == "vertex_paid"
        assert gen_calls[-1]["cache_write_enabled"] is True
    finally:
        await gw.close()
        await _close_clients([*dev_clients, *v_clients], [*dev_transports, *v_transports])


async def test_vertex_auto_404_and_gc_to_developer_fallback_cache_write_contract(settings, store):
    dev_requests: list[tuple[str, dict[str, Any]]] = []
    vertex_requests: list[tuple[str, dict[str, Any]]] = []
    vertex_gc_fail = {"fail": False}

    def dev_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        dev_requests.append((request.url.path, body))
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        return httpx.Response(200, json=interaction_response())

    def vertex_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        vertex_requests.append((request.url.path, body))
        if request.url.path.endswith("interactions"):
            return httpx.Response(404, json={"error": {"message": "not found", "code": 404}})
        if vertex_gc_fail["fail"]:
            return httpx.Response(503, json={"error": {"message": "unavailable", "code": 503}})
        return httpx.Response(200, json=_gc_json_response("来自 Vertex GC 的日记。"))

    dev_clients, dev_transports = _client_pair(dev_handler, vertex=False)
    v_client, v_clients, v_transports = _client_pair(vertex_handler, vertex=True)
    gw = GeminiGateway(
        settings,
        store,
        dev_clients[0],
        dev_clients[1],
        vertex_chat_client=v_client,
    )
    spy = _install_call_spy(gw)
    try:
        # 1) Vertex auto: Interactions 404 -> falls back cleanly to Vertex GC without ValueError
        await gw.routing.set_config(
            {
                **gw.routing.config.model_dump(mode="json"),
                "vertex_enabled": True,
                "vertex_protocol": "auto",
                "vertex_fallback_to_gemini": True,
            }
        )
        out = await gw.generate(
            {"public_data": "404 降级测试"},
            "sub-auto-404",
            scenario=Scenario.DAILY_DIARY,
            budget_lane="patrol",
        )
        assert "Vertex GC" in out
        assert len(vertex_requests) == 2
        assert vertex_requests[0][0].endswith("interactions")
        assert "cache_control" not in vertex_requests[0][1]
        assert "generateContent" in vertex_requests[1][0]
        assert "cacheControl" not in vertex_requests[1][1]

        # 2) Vertex GC 503 -> Stage 3 Developer Interactions fallback:
        #    Vertex GC call uses cache_write_enabled=True (no cacheControl),
        #    Developer fallback uses cache_write_enabled=False and cache_control={"mode": "off"}.
        vertex_gc_fail["fail"] = True
        spy.clear()
        dev_requests.clear()
        vertex_requests.clear()
        await gw.routing.set_config(
            {
                **gw.routing.config.model_dump(mode="json"),
                "vertex_enabled": True,
                "vertex_protocol": "generate_content",
                "vertex_fallback_to_gemini": True,
            }
        )
        out_fb = await gw.generate(
            {"public_data": "GC 失败回退 Developer"},
            "sub-gc-fallback",
            scenario=Scenario.DAILY_DIARY,
            budget_lane="patrol",
        )
        assert out_fb == "你好喵。"
        assert len(vertex_requests) == 1
        assert "cacheControl" not in vertex_requests[0][1]
        dev_inter = [b for p, b in dev_requests if p.endswith("interactions")]
        assert len(dev_inter) == 1
        assert dev_inter[0]["cache_control"] == {"mode": "off"}
        gen_calls = [c for c in spy if c["audit_stage"] == "generation"]
        assert [(c["provider"], c["cache_write_enabled"]) for c in gen_calls] == [
            ("vertex_paid", True),
            ("gemini_paid", False),
        ]
    finally:
        await gw.close()
        await _close_clients([*dev_clients, *v_clients], [*dev_transports, *v_transports])


# ---------------------------------------------------------------------------
# 4. search() and read_urls() (Developer Interactions & Vertex GC)
# ---------------------------------------------------------------------------


async def test_search_disables_cache_writes_on_wire_and_call_spec(settings, store, sdk_pair):
    await store.runtime.web_search.save(WebSearchConfig(enabled=True, daily_limit=10))
    requests: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        return httpx.Response(200, json=grounded_response())

    gw = GeminiGateway(settings, store, *sdk_pair(handler))
    spy = _install_call_spy(gw)
    try:
        rendered = await gw.search("公开资料", "sub-search")
        assert "已核实的公开事实" in rendered

        inter_bodies = [b for p, b in requests if p.endswith("interactions")]
        assert len(inter_bodies) == 1
        assert inter_bodies[0]["store"] is False
        assert inter_bodies[0]["cache_control"] == {"mode": "off"}
        assert inter_bodies[0]["tools"] == [
            {"type": "google_search", "search_types": ["web_search"]}
        ]

        search_calls = [c for c in spy if c["audit_stage"] == "search"]
        assert len(search_calls) == 1
        assert search_calls[0]["has_cache_write_enabled"] is True
        assert search_calls[0]["cache_write_enabled"] is False
    finally:
        await gw.close()


async def test_read_urls_developer_and_vertex_gc_cache_control_and_fallback(settings, store):
    await store.runtime.web_search.save(WebSearchConfig(enabled=True, daily_limit=10))
    target_url = "https://example.org/gemini4-cache"
    dev_requests: list[tuple[str, dict[str, Any]]] = []
    vertex_requests: list[tuple[str, dict[str, Any]]] = []
    vertex_mode = {"fail": False}

    def dev_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        dev_requests.append((request.url.path, body))
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        return httpx.Response(200, json=_url_context_interaction_response(target_url))

    def vertex_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        vertex_requests.append((request.url.path, body))
        if vertex_mode["fail"]:
            return httpx.Response(503, json={"error": {"message": "vertex down", "code": 503}})
        return httpx.Response(
            200,
            json=_gc_json_response(
                "Vertex 读取到的页面正文摘要。",
                url_retrieved=target_url,
            ),
        )

    dev_clients, dev_transports = _client_pair(dev_handler, vertex=False)
    v_client, v_clients, v_transports = _client_pair(vertex_handler, vertex=True)
    gw = GeminiGateway(
        settings,
        store,
        dev_clients[0],
        dev_clients[1],
        vertex_chat_client=v_client,
    )
    spy = _install_call_spy(gw)
    try:
        # 1) Developer Interactions read_urls: cache_control off + cache_write_enabled=False
        out_dev = await gw.read_urls([target_url], "sub-url-dev")
        assert "缓存写入控制参数" in out_dev
        dev_inter = [b for p, b in dev_requests if p.endswith("interactions")]
        assert len(dev_inter) == 1
        assert dev_inter[0]["store"] is False
        assert dev_inter[0]["cache_control"] == {"mode": "off"}
        assert dev_inter[0]["tools"] == [{"type": "url_context"}]
        search_calls = [c for c in spy if c["audit_stage"] == "search"]
        assert [(c["provider"], c["cache_write_enabled"]) for c in search_calls] == [
            ("gemini_paid", False)
        ]

        # 2) Vertex GenerateContent read_urls: omits cache_control (no ValueError) +
        #    cache_write_enabled=True
        spy.clear()
        await gw.routing.set_config(
            {
                **gw.routing.config.model_dump(mode="json"),
                "vertex_enabled": True,
                "vertex_fallback_to_gemini": True,
                "vertex_project": "demo-proj",
                "vertex_location": "global",
            }
        )
        out_vtx = await gw.read_urls([target_url], "sub-url-vtx")
        assert "Vertex 读取到的页面正文摘要" in out_vtx
        assert len(vertex_requests) == 1
        assert "generateContent" in vertex_requests[0][0]
        assert "cacheControl" not in vertex_requests[0][1]
        assert "cache_control" not in vertex_requests[0][1]
        search_calls = [c for c in spy if c["audit_stage"] == "search"]
        assert [(c["provider"], c["cache_write_enabled"]) for c in search_calls] == [
            ("vertex_paid", True)
        ]

        # 3) Vertex failure -> Developer Interactions fallback
        spy.clear()
        dev_requests.clear()
        vertex_requests.clear()
        vertex_mode["fail"] = True
        out_fb = await gw.read_urls([target_url], "sub-url-fb")
        assert "缓存写入控制参数" in out_fb
        assert len(vertex_requests) == 1
        assert "cacheControl" not in vertex_requests[0][1]
        dev_inter = [b for p, b in dev_requests if p.endswith("interactions")]
        assert len(dev_inter) == 1
        assert dev_inter[0]["cache_control"] == {"mode": "off"}
        search_calls = [c for c in spy if c["audit_stage"] == "search"]
        assert [(c["provider"], c["cache_write_enabled"]) for c in search_calls] == [
            ("vertex_paid", True),
            ("gemini_paid", False),
        ]
    finally:
        await gw.close()
        await _close_clients([*dev_clients, *v_clients], [*dev_transports, *v_transports])


# ---------------------------------------------------------------------------
# 5. screen() (decisions.create / gemini-decision-2) is untouched
# ---------------------------------------------------------------------------


async def test_screen_decisions_api_untouched_no_cache_control(settings, store, message, sdk_pair):
    requests: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        return httpx.Response(200, json=decision_response())

    gw = GeminiGateway(settings, store, *sdk_pair(handler))
    spy = _install_call_spy(gw)
    try:
        route = await gw.screen(
            {"current_message": "你好"},
            "sub-screen-in",
            purpose="message",
            message=message,
        )
        assert route == "chat"
        out_verdict = await gw.screen(
            {"generated_text": "你好喵！"},
            "sub-screen-out",
            purpose="output",
            message=message,
        )
        assert out_verdict == "chat"

        assert len(requests) == 2
        for path, body in requests:
            assert path.endswith("/decisions")
            assert body["model"] == settings.decision_model
            assert "cache_control" not in body
            assert "cacheControl" not in body
        assert all(not c["has_cache_write_enabled"] for c in spy)
    finally:
        await gw.close()
