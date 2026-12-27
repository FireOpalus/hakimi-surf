"""Comprehensive tests for 「小猫随手涂鸦板」 (Safe Doodle/Sketch Board)."""

from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import io
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr, ValidationError

from hakimi.app import create_app
from hakimi.bot_server import assemble_chat_input, prompt_context
from hakimi.doodle import (
    configure_remote_bridge,
    doc_render_doodle_online,
    doodle_quota_remaining,
    record_doodle_attempt,
    render_doodle_async,
    scrub_and_validate_doodle_spec,
)
from hakimi.gemini_generate import SchemaRetryGuard
from hakimi.limits_policy import ContentToolsConfig
from hakimi.models import Message
from hakimi.outbound_actions import CHAT_RESPONSE_FORMAT, ChatActions, parse_actions
from hakimi.outgoing import deliver_actions, platform_supports_image
from hakimi.prefix_runtime import StaticPrefixes
from hakimi.rest_policy import RestHoursConfig
from hakimi.routing import RouteDecision
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi_plugin_sdk.doodle_schema import (
    DOODLE_EXPRESSIONS,
    DOODLE_LAYOUTS,
    DOODLE_MAX_ELEMENTS,
    DOODLE_MAX_PAYLOAD_BYTES,
    DOODLE_STAMP_KINDS,
    DOODLE_THEMES,
    DoodleSpec,
    build_diary_mood_doodle_spec,
    build_preset_doodle_spec,
    resolve_doodle_mood,
    sanitize_doodle_spec_json,
)
from plugins.doc_render.doodle import DoodleRenderError, render_doodle_bytes
from plugins.doc_render.plugin_main import ACTION_RENDER_DOODLE
from tests.fakes import FakeBili, FakeGateway, FakeSender, call_guard, recorded_kwargs
from tests.test_admin import TOKEN
from tests.test_plugin_doc_render import doc_render_bus_env as doc_render_bus_env
from tests.test_v20_phase1_modules_and_world_state import V181_STATIC_PREFIX_DIGESTS

REPO_ROOT = Path(__file__).resolve().parents[1]


def _action_json(
    *,
    bubbles: list[str] | None = None,
    abstain: bool = False,
    doodle_spec: str | None = None,
    search_query: str | None = None,
) -> str:
    return json.dumps(
        {
            "abstain": abstain,
            "bubbles": bubbles if bubbles is not None else ["给你画好啦喵~"],
            "anchor": {"reply_id": None, "mentions": []},
            "sticker": {"label": None, "timing": "after_text"},
            "image_digest": None,
            "emoji_like": None,
            "poke_qq": None,
            "save_meme_label": None,
            "set_longnick": None,
            "affection_delta": 0,
            "affection_deltas": None,
            "trigger_action": None,
            "voice_text": None,
            "sing_song": None,
            "sing_segment": None,
            "audio_gist": None,
            "search_query": search_query,
            "bili_lookup": None,
            "doodle_spec": doodle_spec,
        },
        ensure_ascii=False,
    )


def _make_job(store, msg, job_id: str = "job-doodle-1") -> dict[str, Any]:
    return {
        "id": job_id,
        "kind": "message",
        "scope": store.session_scope(msg),
        "subject": store.subject(msg),
        "expires": time.time() + 600,
        "payload": msg.model_dump(),
    }


async def _wait_until(predicate, *, max_wait: float = 3.0) -> None:
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.015)
    raise AssertionError("condition not met before timeout")


# ---------------------------------------------------------------------------
# 1. Schema, bounds, secret scrubbing & static security audits
# ---------------------------------------------------------------------------


def test_doodle_schema_strict_bounds_and_secret_scrubbing(settings):
    # Valid preset round-trips cleanly.
    spec = build_preset_doodle_spec("smug", "测试涂鸦喵~", theme="lavender", title="小测验")
    raw = spec.model_dump_json(exclude_none=True)
    cleaned = sanitize_doodle_spec_json(raw)
    assert cleaned is not None
    assert DoodleSpec.model_validate_json(cleaned).theme == "lavender"

    # Diary mood spec builds valid DoodleSpec from diary summary text.
    diary_spec = build_diary_mood_doodle_spec("2026-12-13", "今天搞定了很多新功能，开心上线！")
    assert diary_spec.theme == "lavender" and "2026-12-13" in diary_spec.title

    # Mood aliases resolve both English and Chinese.
    assert resolve_doodle_mood("得意") == "smug"
    assert resolve_doodle_mood("困") == "sleepy"
    assert resolve_doodle_mood("贴贴") == "uwu"
    assert resolve_doodle_mood("unknown_mood") is None

    # Extra fields forbidden.
    with pytest.raises(ValidationError):
        DoodleSpec.model_validate(
            {
                "width": 512,
                "height": 512,
                "unexpected": True,
                "elements": [{"type": "stamp", "kind": "star", "cx": 500, "cy": 500, "size": 80}],
            }
        )

    # Pixel ceiling (1200 * 1600 = 1_920_000 > DOODLE_MAX_PIXELS = 1_440_000).
    with pytest.raises(ValidationError):
        DoodleSpec.model_validate(
            {
                "width": 1200,
                "height": 1600,
                "elements": [{"type": "stamp", "kind": "star", "cx": 500, "cy": 500, "size": 80}],
            }
        )

    # Panel > 0 forbidden on single layout.
    with pytest.raises(ValidationError):
        DoodleSpec.model_validate(
            {
                "layout": "single",
                "elements": [
                    {"type": "stamp", "panel": 2, "kind": "star", "cx": 500, "cy": 500, "size": 80}
                ],
            }
        )

    # Element count > 64 rejected.
    with pytest.raises(ValidationError):
        DoodleSpec.model_validate(
            {
                "elements": [
                    {"type": "stamp", "kind": "star", "cx": 100, "cy": 100, "size": 40}
                    for _ in range(DOODLE_MAX_ELEMENTS + 1)
                ]
            }
        )

    # Total vertices > 1024 rejected (17 strokes * 64 pts = 1088 > 1024).
    with pytest.raises(ValidationError):
        DoodleSpec.model_validate(
            {
                "elements": [
                    {
                        "type": "stroke",
                        "points": [[float(i * 10), float(i * 10)] for i in range(64)],
                    }
                    for _ in range(17)
                ]
            }
        )

    # Total text chars > 1200 rejected (8 texts * 160 chars = 1280 > 1200).
    with pytest.raises(ValidationError):
        DoodleSpec.model_validate(
            {"elements": [{"type": "text", "x": 50, "y": 50, "text": "猫" * 160} for _ in range(8)]}
        )

    # Invalid hex color & NaN rejected.
    assert (
        sanitize_doodle_spec_json(
            '{"elements":[{"type":"text","x":10,"y":10,"text":"hi","color":"red"}]}'
        )
        is None
    )
    assert (
        sanitize_doodle_spec_json(
            '{"elements":[{"type":"stamp","kind":"star","cx":NaN,"cy":100,"size":50}]}'
        )
        is None
    )

    # Payload exceeding 16_384 bytes rejected BEFORE parsing.
    oversized = '{"title":"' + ("a" * DOODLE_MAX_PAYLOAD_BYTES) + '","elements":[]}'
    assert sanitize_doodle_spec_json(oversized) is None

    # Secret scrubbing rejects configured secrets in title or text.
    secret_val = settings.gemini_api_key.get_secret_value()
    assert len(secret_val) >= 8
    leak_spec = build_preset_doodle_spec("happy", f"key={secret_val}")
    with pytest.raises(Rejected, match="doodle_spec_invalid"):
        scrub_and_validate_doodle_spec(leak_spec, settings=settings)


def test_doodle_ast_security_and_static_prefix_digests_unchanged(settings):
    # 1. SDK doodle_schema must never import hakimi.* or network libraries.
    schema_path = REPO_ROOT / "src" / "hakimi_plugin_sdk" / "doodle_schema.py"
    doodle_path = REPO_ROOT / "plugins" / "doc_render" / "doodle.py"
    forbidden = {"httpx", "aiohttp", "requests", "urllib", "socket", "subprocess", "shutil"}

    for path in (schema_path, doodle_path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert top not in forbidden
                    if path == schema_path:
                        assert top != "hakimi"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                assert top not in forbidden
                if path == schema_path:
                    assert top != "hakimi"
            if path == doodle_path and isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "open":
                    raise AssertionError("plugins/doc_render/doodle.py must not call open()")

    # 2. V181_STATIC_PREFIX_DIGESTS stay byte-identical (persona & ACTION_INSTRUCTION untouched).
    prefixes = StaticPrefixes()
    buckets = {
        "owner_dm": Message(
            platform="onebot",
            bot_id=settings.onebot_self_id,
            event_id="p1",
            user_id=settings.owner_qq_id,
            kind="private",
            conversation_id=settings.owner_qq_id,
            text="hi",
            addressed=True,
            created_at=1.0,
        ),
        "friend_dm": Message(
            platform="onebot",
            bot_id=settings.onebot_self_id,
            event_id="p2",
            user_id="30000",
            kind="private",
            conversation_id="30000",
            text="hi",
            addressed=True,
            created_at=1.0,
        ),
        "group": Message(
            platform="onebot",
            bot_id=settings.onebot_self_id,
            event_id="p3",
            user_id="30000",
            kind="group",
            conversation_id="40000",
            text="hi",
            addressed=True,
            created_at=1.0,
        ),
    }
    for bucket, msg in buckets.items():
        text = prefixes.get(prompt_context(msg, settings), settings.onebot_self_id)
        assert (
            hashlib.sha256(text.encode("utf-8")).hexdigest() == V181_STATIC_PREFIX_DIGESTS[bucket]
        )


# ---------------------------------------------------------------------------
# 2. Pillow 2x SSAA renderer: all primitives, stamps, themes, layouts, timeouts
# ---------------------------------------------------------------------------


def test_pillow_doodle_renderer_all_primitives_stamps_themes_and_layouts():
    # Exercise all 9 primitive types & all 15 stamps in one rich spec.
    elements: list[dict[str, Any]] = [
        {
            "type": "rect",
            "x": 20,
            "y": 20,
            "w": 960,
            "h": 960,
            "radius": 36,
            "fill": "#ffffff",
            "stroke": "#c4b5fd",
            "stroke_width": 4,
        },
        {
            "type": "ellipse",
            "cx": 500,
            "cy": 520,
            "rx": 220,
            "ry": 120,
            "fill": "#f5f3ff",
            "stroke": "#8b5cf6",
            "stroke_width": 3,
        },
        {
            "type": "polygon",
            "points": [[120, 780], [220, 720], [320, 780], [220, 840]],
            "fill": "#fde68a",
            "stroke": "#d97706",
            "stroke_width": 3,
        },
        {
            "type": "stroke",
            "points": [[100, 880], [260, 830], [420, 910], [580, 840], [740, 895]],
            "color": "#7c3aed",
            "width": 7,
            "smooth": True,
            "dashed": False,
        },
        {
            "type": "stroke",
            "points": [[120, 930], [500, 930], [880, 930]],
            "color": "#ec4899",
            "width": 5,
            "smooth": False,
            "dashed": True,
        },
        {
            "type": "line",
            "x1": 120,
            "y1": 240,
            "x2": 320,
            "y2": 340,
            "color": "#3b82f6",
            "width": 6,
            "arrow": True,
        },
        {
            "type": "arc",
            "cx": 760,
            "cy": 780,
            "rx": 80,
            "ry": 60,
            "start_deg": 10,
            "end_deg": 170,
            "color": "#10b981",
            "width": 6,
        },
        {
            "type": "speech_bubble",
            "x": 80,
            "y": 40,
            "w": 410,
            "h": 140,
            "text": "中文自动换行测试：今天也在愉快画画喵！",
            "tail": "bottom_left",
            "style": "speech",
            "font_size": 22,
        },
        {
            "type": "speech_bubble",
            "x": 520,
            "y": 40,
            "w": 400,
            "h": 140,
            "text": "思考泡泡测试…",
            "tail": "bottom_right",
            "style": "thought",
            "font_size": 22,
        },
        {
            "type": "speech_bubble",
            "x": 540,
            "y": 210,
            "w": 360,
            "h": 110,
            "text": "哇！喊话泡泡！",
            "tail": "none",
            "style": "shout",
            "font_size": 22,
        },
        {
            "type": "text",
            "x": 500,
            "y": 655,
            "text": "居中中文标注文本",
            "color": "#2b2140",
            "font_size": 24,
            "align": "center",
            "max_width": 500,
        },
    ]
    for idx, kind in enumerate(DOODLE_STAMP_KINDS):
        col = idx % 5
        row = idx // 5
        elements.append(
            {
                "type": "stamp",
                "kind": kind,
                "cx": 140 + col * 180,
                "cy": 380 + row * 120,
                "size": 90,
                "expression": DOODLE_EXPRESSIONS[idx % len(DOODLE_EXPRESSIONS)],
            }
        )

    rendered_png = render_doodle_bytes(
        {
            "width": 768,
            "height": 768,
            "format": "png",
            "theme": "notebook",
            "title": "全图元验收测试",
            "elements": elements,
        }
    )
    assert rendered_png.image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert rendered_png.mime_type == "image/png"
    assert rendered_png.byte_size <= 2_500_000
    with Image.open(io.BytesIO(rendered_png.image_bytes)) as img:
        assert img.size == (768, 768)

    # JPEG output + all themes + all layouts + all expressions.
    for theme in DOODLE_THEMES:
        preset = build_preset_doodle_spec("happy", f"主题 {theme}", theme=theme)
        out = render_doodle_bytes(preset.model_copy(update={"format": "jpeg"}))
        assert out.image_bytes.startswith(b"\xff\xd8\xff")
        assert out.mime_type == "image/jpeg"

    for layout in DOODLE_LAYOUTS:
        preset = build_preset_doodle_spec("uwu", f"版式 {layout}", layout=layout)
        out = render_doodle_bytes(preset)
        assert out.image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        assert out.layout == layout

    for expr in DOODLE_EXPRESSIONS:
        out = render_doodle_bytes(build_preset_doodle_spec(expr, f"表情 {expr}"))
        assert out.image_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    # Cooperative deadline enforcement.
    with pytest.raises(TimeoutError):
        render_doodle_bytes(
            build_preset_doodle_spec("happy", "超时"), deadline=time.monotonic() - 1
        )

    # Invalid payload raises DoodleRenderError.
    with pytest.raises(DoodleRenderError, match="doodle_spec_invalid"):
        render_doodle_bytes("not-json")


# ---------------------------------------------------------------------------
# 3. Remote PluginBus RPC (`doc_render.render_doodle`) & fallback / remote_only
# ---------------------------------------------------------------------------


async def test_doc_render_doodle_rpc_over_plugin_bus_and_remote_only(doc_render_bus_env):
    svc, bus, plugin, _pipe = doc_render_bus_env
    settings = svc.s
    try:
        await _wait_until(lambda: doc_render_doodle_online(bus))
        assert bus.has_tool("doc_render", ACTION_RENDER_DOODLE)
        snap = plugin.status_snapshot()
        assert "doodle_themes" in snap and "doodle_stamps" in snap

        # Exercise multi-chunk outbound blob.get by lowering WS frame cap cleanly.
        spec = build_preset_doodle_spec("smug", "走插件总线渲染喵~", layout="grid_2x2")
        orig_client_cap = plugin.client.max_frame_bytes
        orig_bus_cap = settings.plugin_bus_ws_max_frame_bytes
        try:
            plugin.client.max_frame_bytes = 32_768
            settings.plugin_bus_ws_max_frame_bytes = 32_768
            raw, mime, fname = await render_doodle_async(spec, plugin_bus=bus, settings=settings)
        finally:
            plugin.client.max_frame_bytes = orig_client_cap
            settings.plugin_bus_ws_max_frame_bytes = orig_bus_cap
        assert mime == "image/png" and fname == "doodle.png"
        assert raw.startswith(b"\x89PNG\r\n\x1a\n")
        assert len(raw) > 20 * 1024
        with Image.open(io.BytesIO(raw)) as img:
            assert img.size == (880, 880)

        # Disconnect plugin -> strict remote_only rejects; non-strict falls back cleanly.
        await plugin.close()
        await _wait_until(lambda: not doc_render_doodle_online(bus))

        with pytest.raises(Rejected, match="doc_render_remote_unavailable"):
            await render_doodle_async(spec, plugin_bus=bus, settings=settings, remote_only=True)

        fb_raw, fb_mime, _ = await render_doodle_async(
            spec, plugin_bus=bus, settings=settings, remote_only=False
        )
        assert fb_mime == "image/png" and fb_raw.startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        configure_remote_bridge(None)


# ---------------------------------------------------------------------------
# 4. ChatActions, SchemaRetryGuard, prompt hint & full chat/command/delivery
# ---------------------------------------------------------------------------


def test_chat_actions_and_prompt_hint_for_doodle(settings, message):
    assert "doodle_spec" in CHAT_RESPONSE_FORMAT["properties"]
    assert "doodle_spec" in CHAT_RESPONSE_FORMAT["required"]
    assert set(CHAT_RESPONSE_FORMAT["required"]) == set(ChatActions.model_fields)

    spec_json = build_preset_doodle_spec("happy", "你好呀喵").model_dump_json(exclude_none=True)

    # allow_doodle=False strips doodle_spec.
    raw = _action_json(bubbles=[""], doodle_spec=spec_json)
    parsed_off, _ = parse_actions(raw, public=True, settings=settings, allow_doodle=False)
    assert parsed_off.doodle_spec is None

    # allow_doodle=True preserves canonical JSON.
    parsed_on, _ = parse_actions(raw, public=True, settings=settings, allow_doodle=True)
    assert parsed_on.doodle_spec is not None
    assert DoodleSpec.model_validate_json(parsed_on.doodle_spec).theme == "cream"

    # abstain=True clears doodle_spec in both SchemaRetryGuard and parse_actions.
    raw_abs = _action_json(bubbles=[""], abstain=True, doodle_spec=spec_json)
    norm_abs, abstained, search_only = SchemaRetryGuard._validate_chat_actions(raw_abs)
    assert abstained is True and search_only is False
    assert ChatActions.model_validate_json(norm_abs).doodle_spec is None

    # Non-abstain doodle + search_query is NOT treated as search_turn_only (must still be screened).
    raw_both = _action_json(bubbles=[""], doodle_spec=spec_json, search_query="test")
    _, abstained2, search_only2 = SchemaRetryGuard._validate_chat_actions(raw_both)
    assert abstained2 is False and search_only2 is False

    # bot_server injects doodle_hint only when doodle_available=True and not sandbox_mode.
    payload = {
        "current_message": "帮我画一只猫",
        "doodle_available": True,
        "doodle_requested": True,
    }
    assembled = assemble_chat_input(payload, message, settings, sandbox_mode=False)
    assert "doodle_hint" in assembled
    assert "小猫随手涂鸦板" in assembled
    assert "明确点名要你画一张图" in assembled

    assembled_sandbox = assemble_chat_input(payload, message, settings, sandbox_mode=True)
    assert "doodle_hint" not in assembled_sandbox


@pytest.mark.parametrize("audience", ["group", "guest", "owner"])
async def test_diary_doodle_rechecks_legacy_public_summary(settings, store, message, audience):
    from tests.test_social_integration import group, process

    settings.doodle_enabled = True

    class Doodler(FakeSender):
        async def send_meme(self, msg, data_b64, **kwargs):
            return {"message_id": 7001}

    svc = Service(settings, store, FakeGateway(), FakeBili(), Doodler())
    try:
        await svc.life_engine.initialize()
        now = time.time()
        day = svc.diary.local(now).date().isoformat()
        event = await svc.world_state.publish_event(
            "hands", "hands_task_completed", {"reply_scope": "owner:20000"}, "high", now=now
        )
        await svc.diary.world_event(
            "milestone:" + event.id, "hands", event.event_type, "旧私聊标题", now=now
        )
        await svc.diary.world_event("safe", "other", "test", "公开动态", now=now)
        async with store.transaction():
            key = store.vault.digest("daily-summary", settings.namespace, day)
            await store.db.execute(
                "INSERT INTO roaming_summaries VALUES (?,?,?,?,?)",
                (day, "legacy", store.vault.seal(key, "旧私聊摘要"), "done", now),
            )
            await store.db.execute("INSERT INTO roaming_public_summaries VALUES (?)", (day,))
        msg = message.model_copy(update={"text": "/涂鸦 日记", "command_text": "/涂鸦 日记"})
        if audience == "group":
            msg = group(msg, text=msg.text, command_text=msg.command_text)
        elif audience == "guest":
            msg = msg.model_copy(update={"conversation_id": "30000", "user_id": "30000"})
        await process(svc, msg)
        spec = (await store.claim_reply())["actions"]["doodle_spec"]
        if audience == "owner":
            assert "旧私聊摘要" in spec
        else:
            assert "旧私聊" not in spec
            assert "公开动态" in spec
    finally:
        await svc.stop()


async def test_doodle_commands_qq_and_telegram_delivery_quota_and_offline_fallback(
    settings, store, message
):
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    settings.send_delay_min = 0
    settings.send_delay_max = 0
    settings.doodle_enabled = True
    settings.doodle_daily_limit_per_user = 2

    qq_sent: list[tuple[str, Any]] = []

    class _DoodleSender(FakeSender):
        async def send_meme(self, msg, data_b64, *, before_send=None, as_sticker=True, **_kw):
            del before_send
            qq_sent.append(("meme", msg.conversation_id, as_sticker, data_b64[:32], len(data_b64)))
            return {"message_id": 7001}

        async def send_action_bubble(self, msg, segments, *, targets=None, before_send=None):
            del targets, before_send
            qq_sent.append(("bubble", msg.conversation_id, segments[-1]["data"]["text"]))
            return {"message_id": 7002}

    gw = FakeGateway()
    svc = Service(settings, store, gw, FakeBili(), _DoodleSender())
    try:
        # 1. `/涂鸦` with no args returns help text (0 Token).
        help_msg = message.model_copy(update={"event_id": "evt-d-help", "text": "/涂鸦"})
        await svc.handle_message(_make_job(store, help_msg, "job-d-help"))
        assert gw.calls == []
        help_reply = await store.claim_reply()
        assert help_reply is not None and "/涂鸦 预设" in help_reply["text"]

        # 2. `/涂鸦 预设 得意 下班啦！` queues 0-Token doodle -> QQ send_meme(as_sticker=False).
        preset_msg = message.model_copy(
            update={"event_id": "evt-d-preset", "text": "/涂鸦 预设 得意 下班啦！"}
        )
        await svc.handle_message(_make_job(store, preset_msg, "job-d-preset"))
        assert gw.calls == []
        preset_reply = await store.claim_reply()
        assert preset_reply is not None
        assert preset_reply["actions"]["doodle_spec"]
        assert await deliver_actions(svc, preset_reply)
        assert any(item[0] == "meme" and item[2] is False for item in qq_sent)

        # 3. `/涂鸦 日记` reads today's diary read-only (zero Drive writes) and renders doodle.
        # Seed a private-only summary and verify group chat does NOT leak it!
        day = svc.diary.local().date().isoformat()
        await svc.diary.initialize()
        key = store.vault.digest("daily-summary", settings.namespace, day)
        async with store.transaction():
            await store.db.execute(
                "INSERT OR REPLACE INTO roaming_summaries VALUES (?,?,?,'done',?)",
                (
                    day,
                    "in-hash",
                    store.vault.seal(key, "OWNER_SECRET_PRIVATE_DIARY_NOTE"),
                    time.time(),
                ),
            )
        gid = next(iter(settings.onebot_allowed_groups))
        grp_diary_msg = message.model_copy(
            update={
                "event_id": "evt-d-grp-diary",
                "kind": "group",
                "conversation_id": gid,
                "user_id": "30001",
                "addressed": True,
                "text": "/涂鸦 日记",
            }
        )
        await svc.handle_message(_make_job(store, grp_diary_msg, "job-d-grp-diary"))
        grp_diary_reply = await store.claim_reply()
        assert grp_diary_reply is not None
        grp_spec_json = grp_diary_reply["actions"]["doodle_spec"]
        assert "OWNER_SECRET_PRIVATE_DIARY_NOTE" not in grp_spec_json

        # Owner DM `/涂鸦 日记` CAN read the owner summary cleanly (still 0 Drive writes).
        owner_diary_msg = message.model_copy(
            update={"event_id": "evt-d-owner-diary", "text": "/涂鸦 日记"}
        )
        await svc.handle_message(_make_job(store, owner_diary_msg, "job-d-owner-diary"))
        owner_diary_reply = await store.claim_reply()
        assert owner_diary_reply is not None
        assert "OWNER_SECRET_PRIVATE_DIARY_NOTE" in owner_diary_reply["actions"]["doodle_spec"]

        # 4. Telegram delivery via send_platform_image -> module.send_media(kind="image").
        tg_calls: list[dict[str, Any]] = []

        class _FakeTelegramModule:
            inactive_reason = ""
            supports_sticker = True
            supports_rich_card = True
            supports_reply_anchor = True

            def authorize_chat(self, _msg, _settings, *, bot_exempt=False):
                del bot_exempt
                return True

            def permits_chat_export(self, _msg, _consumer):
                return False

            async def send_media(self, msg, raw_bytes, **kwargs):
                tg_calls.append({"msg": msg, "bytes": raw_bytes, "kwargs": kwargs})
                return "tg-photo-88"

            async def send_chat(self, msg, text, **kwargs):
                tg_calls.append({"msg": msg, "text": text, "kwargs": kwargs})
                return "tg-text-89"

        tg_mod = _FakeTelegramModule()
        svc.modules.chat_platforms["telegram"] = tg_mod  # type: ignore[index]
        tg_msg = message.model_copy(
            update={
                "platform": "telegram",
                "bot_id": "tg-bot-1",
                "kind": "private",
                "user_id": "90001",
                "conversation_id": "90001",
                "event_id": "tg-evt-1",
                "text": "/涂鸦 预设 uwu 跨平台测试",
            }
        )
        assert platform_supports_image(svc, tg_msg) is True
        tg_spec = build_preset_doodle_spec("uwu", "Telegram 涂鸦测试").model_dump_json(
            exclude_none=True
        )
        await store.enqueue_reply(
            "job-tg-doodle",
            tg_msg,
            "",
            session_epoch=0,
            actions={
                "abstain": False,
                "bubbles": [""],
                "anchor": {"reply_id": "tg-evt-1", "mentions": []},
                "sticker": {"label": None, "timing": "after_text"},
                "image_digest": None,
                "folded": None,
                "watermark": 0,
                "public": True,
                "doodle_spec": tg_spec,
            },
        )
        assert await deliver_actions(svc, await store.claim_reply())
        assert len(tg_calls) == 1
        assert tg_calls[0]["kwargs"]["kind"] == "image"
        assert tg_calls[0]["kwargs"]["mime_type"] == "image/png"
        assert tg_calls[0]["bytes"].startswith(b"\x89PNG\r\n\x1a\n")

        # 5. Offline remote_only graceful text fallback when no text bubble was sent.
        qq_sent.clear()
        configure_remote_bridge(svc.plugin_bus, remote_only=True)
        await store.enqueue_reply(
            "job-doodle-offline",
            message,
            "",
            session_epoch=0,
            actions={
                "abstain": False,
                "bubbles": [""],
                "anchor": {"reply_id": None, "mentions": []},
                "sticker": {"label": None, "timing": "after_text"},
                "image_digest": None,
                "folded": None,
                "watermark": 0,
                "public": False,
                "doodle_spec": tg_spec,
            },
        )
        assert await deliver_actions(svc, await store.claim_reply())
        assert any(item[0] == "bubble" and "画板暂时掉线" in item[2] for item in qq_sent)
        configure_remote_bridge(None)

        # 6. Per-user daily quota enforcement (ordinary user capped at 2; owner DM exempt).
        member_msg = message.model_copy(
            update={
                "kind": "group",
                "conversation_id": gid,
                "user_id": "30099",
                "addressed": True,
                "event_id": "evt-quota-1",
                "text": "/涂鸦 预设 happy 1",
            }
        )
        ok, used, cap = await doodle_quota_remaining(store, member_msg, settings)
        assert ok is True and used == 0 and cap == 2
        await record_doodle_attempt(store, member_msg)
        await record_doodle_attempt(store, member_msg)
        ok2, used2, _ = await doodle_quota_remaining(store, member_msg, settings)
        assert ok2 is False and used2 == 2
        # Command immediately rejects with friendly limit text.
        blocked_text = await svc.command(member_msg)
        assert isinstance(blocked_text, str) and "笔尖都秃了" in blocked_text
        # Owner DM remains exempt even after 2 doodles.
        await record_doodle_attempt(store, message)
        await record_doodle_attempt(store, message)
        owner_ok, _, _ = await doodle_quota_remaining(
            store, message, settings, is_owner_private=True
        )
        assert owner_ok is True
    finally:
        configure_remote_bridge(None)
        await svc.stop()


async def test_freeform_doodle_command_passes_through_to_llm_and_recaps(settings, store, message):
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    settings.doodle_enabled = True
    generated_spec = build_preset_doodle_spec("happy", "敲代码的小猫").model_dump_json(
        exclude_none=True
    )

    class _DoodleGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.intent = RouteDecision("chat", tier=1)

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            self.calls.append(
                ("generate", copy.deepcopy(payload), subject, recorded_kwargs(kwargs))
            )
            assert payload.get("doodle_available") is True
            assert payload.get("doodle_requested") is True
            assert kwargs["route"].tier == 2
            return _action_json(bubbles=[""], doodle_spec=generated_spec)

    class _ImageSender(FakeSender):
        async def send_meme(self, msg, data_b64, *, before_send=None, as_sticker=True, **_kw):
            del msg, data_b64, before_send, as_sticker
            return {"message_id": 7101}

    gw = _DoodleGateway()
    svc = Service(settings, store, gw, FakeBili(), _ImageSender())
    try:
        # Simulate doc_render.render_doodle being online on plugin_bus.
        orig_has_tool = svc.plugin_bus.has_tool
        svc.plugin_bus.has_tool = (  # type: ignore[method-assign]
            lambda pid, act: (
                (pid == "doc_render" and act == ACTION_RENDER_DOODLE) or orig_has_tool(pid, act)
            )
        )
        recaps: list[str] = []
        svc._record_owner_turn_recap = lambda _m, txt: recaps.append(txt)  # type: ignore[method-assign]

        msg = message.model_copy(
            update={"event_id": "evt-freeform-doodle", "text": "/涂鸦 画一只在敲代码的猫"}
        )
        await svc.handle_message(_make_job(store, msg, "job-freeform-doodle"))
        assert len([c for c in gw.calls if c[0] == "generate"]) == 1
        reply = await store.claim_reply()
        assert reply is not None
        assert reply["actions"]["doodle_spec"] is not None
        assert recaps == ["[随手涂鸦]"]
    finally:
        await svc.stop()


async def test_doodle_prompt_is_injected_on_demand_only(settings, store, message):
    from hakimi.doodle import natural_doodle_cue

    for positive in (
        "帮我画一只猫",
        "画个四格漫画吐槽一下",
        "用小画板涂鸦一张",
        "来张简笔画",
        "你会画画吗",
        "draw me a cat",
    ):
        assert natural_doodle_cue(positive) is True, positive
    for negative in (
        "今天中午吃啥",
        "我在看动画片",
        "这个视频画面好糊画质一般",
        "推荐几本漫画",
        "别画饼了",
        "明天计划去图书馆",
    ):
        assert natural_doodle_cue(negative) is False, negative

    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    settings.doodle_enabled = True
    seen_payloads: list[dict[str, Any]] = []

    class _SpyGateway(FakeGateway):
        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            seen_payloads.append(copy.deepcopy(payload))
            return _action_json(bubbles=["收到喵~"])

    class _ImageSender(FakeSender):
        async def send_meme(self, msg, data_b64, *, before_send=None, as_sticker=True, **_kw):
            del msg, data_b64, before_send, as_sticker
            return {"message_id": 7102}

    svc = Service(settings, store, _SpyGateway(), FakeBili(), _ImageSender())
    try:
        orig_has_tool = svc.plugin_bus.has_tool
        svc.plugin_bus.has_tool = (  # type: ignore[method-assign]
            lambda pid, act: (
                (pid == "doc_render" and act == ACTION_RENDER_DOODLE) or orig_has_tool(pid, act)
            )
        )

        # Ordinary chat: doodle_available is NOT injected (0-token idle overhead).
        plain_msg = message.model_copy(
            update={"event_id": "evt-doodle-plain", "text": "今天天气不错呀"}
        )
        await svc.handle_message(_make_job(store, plain_msg, "job-doodle-plain"))
        assert seen_payloads[-1].get("doodle_available") is None
        assert "doodle_hint" not in assemble_chat_input(seen_payloads[-1], plain_msg, settings)

        # Natural drawing request: doodle_available IS injected without needing `/涂鸦`.
        draw_msg = message.model_copy(
            update={"event_id": "evt-doodle-nl", "text": "帮我画一只偷懒的小猫"}
        )
        await svc.handle_message(_make_job(store, draw_msg, "job-doodle-nl"))
        assert seen_payloads[-1].get("doodle_available") is True
        assert seen_payloads[-1].get("doodle_requested") is None
        assert "doodle_hint" in assemble_chat_input(seen_payloads[-1], draw_msg, settings)
    finally:
        await svc.stop()


# ---------------------------------------------------------------------------
# 5. Admin API: ContentToolsConfig persistence + rate-limited doodle-preview
# ---------------------------------------------------------------------------


async def test_admin_content_tools_doodle_policy_and_preview_endpoint(settings):
    settings.admin_token = SecretStr(TOKEN)
    headers = {"Authorization": "Bearer " + TOKEN}
    app = create_app(settings.model_copy(), gateway_factory=FakeGateway, start_workers=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
        ) as client:
            # 1. Unauthenticated preview is rejected (401).
            unauth = await client.post("/admin/api/content-tools/doodle-preview", json={})
            assert unauth.status_code == 401

            # 2. ContentToolsConfig exposes doodle fields and validates bounds.
            initial = (await client.get("/admin/api/content-tools", headers=headers)).json()
            assert initial["config"]["doodle_enabled"] is True
            assert initial["config"]["doodle_daily_limit_per_user"] == 10

            bad_put = await client.put(
                "/admin/api/content-tools",
                headers=headers,
                json={"doodle_enabled": "yes"},
            )
            assert bad_put.status_code == 400
            bad_put2 = await client.put(
                "/admin/api/content-tools",
                headers=headers,
                json={"doodle_daily_limit_per_user": 101},
            )
            assert bad_put2.status_code == 400

            saved = await client.put(
                "/admin/api/content-tools",
                headers=headers,
                json={
                    "file_read_enabled": True,
                    "file_max_bytes": 131_072,
                    "file_daily_limit_per_user": 12,
                    "text_card_mode": "rich_auto",
                    "doodle_enabled": False,
                    "doodle_daily_limit_per_user": 4,
                },
            )
            assert saved.status_code == 200
            assert saved.json()["config"]["doodle_enabled"] is False
            assert saved.json()["config"]["doodle_daily_limit_per_user"] == 4
            assert ContentToolsConfig.from_settings(app.state.settings).doodle_enabled is False

            # 3. Preset preview returns valid PNG with Cache-Control: no-store.
            preview = await client.post(
                "/admin/api/content-tools/doodle-preview",
                headers=headers,
                json={
                    "mode": "preset",
                    "expression": "smug",
                    "theme": "pink",
                    "caption": "后台预览",
                },
            )
            assert preview.status_code == 200
            assert preview.headers["content-type"] == "image/png"
            assert preview.headers["cache-control"] == "no-store"
            assert preview.content.startswith(b"\x89PNG\r\n\x1a\n")

            # 4. Diary preview mode works read-only.
            diary_preview = await client.post(
                "/admin/api/content-tools/doodle-preview",
                headers=headers,
                json={"mode": "diary"},
            )
            assert diary_preview.status_code == 200
            assert diary_preview.content.startswith(b"\x89PNG\r\n\x1a\n")

            # 5. Custom spec with invalid JSON or secret returns 400.
            bad_custom = await client.post(
                "/admin/api/content-tools/doodle-preview",
                headers=headers,
                json={"mode": "custom", "spec_json": "{not valid json"},
            )
            assert bad_custom.status_code == 400

            secret_val = settings.gemini_api_key.get_secret_value()
            secret_spec = build_preset_doodle_spec("happy", secret_val).model_dump_json(
                exclude_none=True
            )
            secret_custom = await client.post(
                "/admin/api/content-tools/doodle-preview",
                headers=headers,
                json={"mode": "custom", "spec_json": secret_spec},
            )
            assert secret_custom.status_code == 400

            # 6. Rate limiting triggers 429 after 12 calls within 60s window.
            statuses = []
            for _ in range(10):
                r = await client.post(
                    "/admin/api/content-tools/doodle-preview",
                    headers=headers,
                    json={"mode": "preset", "expression": "happy"},
                )
                statuses.append(r.status_code)
            assert 429 in statuses
