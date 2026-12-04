"""Tests for full-length song & section delivery protocol, prompts, limits, and /唱 commands."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from hakimi.affection import AffectionConfig
from hakimi.bot_server import assemble_chat_input
from hakimi.commands import (
    SingCommandReply,
    _parse_sing_command_args,
    handle_sing_command,
    handle_song_list_command,
)
from hakimi.models import AudioRef, Message
from hakimi.modules.adapters import Sender
from hakimi.modules.base import BaseModule
from hakimi.outbound_actions import (
    ACTION_INSTRUCTION,
    CHAT_RESPONSE_FORMAT,
    MAX_SING_SEGMENT_CHARS,
    ChatActions,
    parse_actions,
)
from hakimi.outgoing import deliver_actions, deliver_proactive_jit, platform_supports_full_song
from hakimi.plugin_bus.proxy import (
    _MAX_PLUGIN_SONG_BLOB_BYTES,
    RemoteModuleProxy,
    _PluginSession,
)
from hakimi.plugin_kernel import PluginContext, PluginFiber, PluginKernel
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi.social import OwnerBinding
from hakimi.voice_reply import VoiceReplyClient
from hakimi_plugin_sdk import PluginRpcError
from plugins.telegram.delivery import (
    _MAX_OUTBOUND_SONG_BYTES,
    _MAX_OUTBOUND_VOICE_BYTES,
    handle_voice_delivery,
)
from plugins.telegram.plugin_main import TelegramPlugin
from plugins.telegram.tg_api import TelegramBotApi
from tests.fakes import FakeBili, FakeGateway

TOKEN = "admin-token-for-song-delivery-segments-test"
BOT_TOKEN = "123456:TEST-TG-BOT-TOKEN-SEGMENTS"
BOT_ID = "123456"
OWNER_UID = "900001"
FAKE_MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" * 64
FAKE_OGG = b"OggS" + b"\x00" * 64


def _action_json(**overrides: Any) -> str:
    base: dict[str, Any] = {
        "abstain": False,
        "bubbles": ["好呀~"],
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
        "search_query": None,
        "bili_lookup": None,
    }
    base.update(overrides)
    return json.dumps(base, ensure_ascii=False)


def _song_settings(settings: Any, **overrides: Any) -> Any:
    data: dict[str, Any] = {
        "voice_reply_enabled": True,
        "voice_reply_mode": "all",
        "voice_reply_cooldown_seconds": 30.0,
        "voice_reply_group_cooldown_seconds": 60.0,
        "voice_reply_daily_limit": 40,
        "voice_gateway_url": "",
        "voice_gateway_token": SecretStr(""),
    }
    data.update(overrides)
    return settings.model_copy(update=data)


class _OneBotWire:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._seq = 500

    async def call(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        self.calls.append((action, dict(params)))
        return {"message_id": self._seq}


class _FakeTelegramChatModule(BaseModule):
    module_id = "telegram"
    display_name = "Telegram"
    chat_platforms = ("telegram",)
    recipient_namespaces = ("telegram",)
    supports_voice = True
    supports_sticker = True
    supports_rich_card = True
    supports_emoji_like = True
    supports_typing = True
    supports_quick_ack = True
    supports_reply_anchor = True
    preferred_voice_format = "ogg_opus"

    def __init__(self, settings: Any = None) -> None:
        super().__init__(settings)
        self.enabled = True
        self.sent_chats: list[dict[str, Any]] = []
        self.sent_voices: list[dict[str, Any]] = []
        self._seq = 800

    async def _raw_sensor_summary(self) -> str:
        return ""

    def authorize_chat(self, message: Message, settings: Any, *, bot_exempt: bool = False) -> bool:
        _ = (settings, bot_exempt)
        return message.platform == "telegram"

    def allowed_proactive(self, message: Message, settings: Any) -> bool:
        _ = settings
        return message.platform == "telegram"

    async def send_chat(
        self,
        message: Message,
        text: str,
        *,
        reply_to: str | None = None,
        before_send: Any = None,
    ) -> str:
        if before_send is not None and not await before_send():
            raise Rejected("reply_invalidated")
        self._seq += 1
        self.sent_chats.append({"message": message, "text": text, "reply_to": reply_to})
        return str(self._seq)

    async def send_voice(
        self,
        message: Message,
        audio_bytes: bytes,
        *,
        fmt: str,
        mime_type: str,
        duration_ms: int | None = None,
        title: str | None = None,
        reply_to: str | None = None,
        before_send: Any = None,
    ) -> str:
        if before_send is not None and not await before_send():
            raise Rejected("reply_invalidated")
        self._seq += 1
        self.sent_voices.append(
            {
                "message": message,
                "bytes": audio_bytes,
                "fmt": fmt,
                "mime_type": mime_type,
                "duration_ms": duration_ms,
                "title": title,
                "reply_to": reply_to,
            }
        )
        return str(self._seq)


def _make_tg_message(text: str = "唱一首夜曲", **overrides: Any) -> Message:
    data: dict[str, Any] = {
        "platform": "telegram",
        "bot_id": BOT_ID,
        "event_id": "tg-ev-1",
        "user_id": OWNER_UID,
        "kind": "private",
        "conversation_id": OWNER_UID,
        "text": text,
        "addressed": True,
        "created_at": time.time(),
    }
    data.update(overrides)
    return Message(**data)


# ---------------------------------------------------------------------------
# 1. ChatActions.sing_segment schema, hash lock & parse_actions normalization
# ---------------------------------------------------------------------------


def test_chat_actions_sing_segment_schema_and_normalization(settings: Any) -> None:
    assert "sing_segment" in CHAT_RESPONSE_FORMAT["properties"]
    assert "sing_segment" in CHAT_RESPONSE_FORMAT["required"]
    assert set(CHAT_RESPONSE_FORMAT["required"]) == set(ChatActions.model_fields)
    # ACTION_INSTRUCTION stays byte-identical (KV prefix cache hash lock)
    assert (
        hashlib.sha256(ACTION_INSTRUCTION.encode("utf-8")).hexdigest()
        == "e3ecdd1d2ec6054cea31d59efdeeb2a4bac8d5897862013c4958a63d6c4ec98d"
    )
    assert "sing_segment" not in ACTION_INSTRUCTION

    # Legacy JSON omitting sing_segment still validates cleanly with None default
    legacy = json.loads(_action_json())
    legacy.pop("sing_segment")
    parsed_legacy = ChatActions.model_validate_json(json.dumps(legacy))
    assert parsed_legacy.sing_segment is None

    # Disallowed when allow_sing_song=False
    denied, _ = parse_actions(
        _action_json(sing_song="夜曲", sing_segment="full"),
        public=False,
        settings=settings,
        allow_sing_song=False,
        song_titles=("夜曲",),
    )
    assert denied.sing_song is None
    assert denied.sing_segment is None

    # Disallowed when abstain=True
    abstained, _ = parse_actions(
        _action_json(abstain=True, bubbles=[""], sing_song="夜曲", sing_segment="副歌1"),
        public=False,
        settings=settings,
        allow_sing_song=True,
        song_titles=("夜曲",),
    )
    assert abstained.sing_song is None
    assert abstained.sing_segment is None

    # Disallowed when sing_song is missing or not in allowlist
    unknown, _ = parse_actions(
        _action_json(sing_song="未知曲目", sing_segment="副歌1"),
        public=False,
        settings=settings,
        allow_sing_song=True,
        song_titles=("夜曲",),
    )
    assert unknown.sing_song is None
    assert unknown.sing_segment is None

    no_song, _ = parse_actions(
        _action_json(sing_song=None, sing_segment="副歌1"),
        public=False,
        settings=settings,
        allow_sing_song=True,
        song_titles=("夜曲",),
    )
    assert no_song.sing_segment is None

    # Valid normalization: whitespace cleaned, empty -> None, max 40 chars, secret blocked
    ws_only, _ = parse_actions(
        _action_json(sing_song="夜曲", sing_segment="   \n\t  "),
        public=False,
        settings=settings,
        allow_sing_song=True,
        song_titles=("夜曲",),
    )
    assert ws_only.sing_song == "夜曲"
    assert ws_only.sing_segment is None

    cleaned, _ = parse_actions(
        _action_json(sing_song="夜曲", sing_segment="  副歌1 \n  ", voice_text="不应共存"),
        public=False,
        settings=settings,
        allow_voice=True,
        allow_sing_song=True,
        song_titles=("夜曲",),
    )
    assert cleaned.sing_song == "夜曲"
    assert cleaned.sing_segment == "副歌1"
    assert cleaned.voice_text is None

    long_seg, _ = parse_actions(
        _action_json(sing_song="夜曲", sing_segment="a" * 60),
        public=False,
        settings=settings,
        allow_sing_song=True,
        song_titles=("夜曲",),
    )
    assert long_seg.sing_segment == "a" * MAX_SING_SEGMENT_CHARS

    sec_settings = settings.model_copy(update={"admin_token": SecretStr("super-secret-token-9999")})
    leaked, _ = parse_actions(
        _action_json(sing_song="夜曲", sing_segment="super-secret-token-9999"),
        public=False,
        settings=sec_settings,
        allow_sing_song=True,
        song_titles=("夜曲",),
    )
    assert leaked.sing_segment is None


# ---------------------------------------------------------------------------
# 2. Prompt hints & service_turn song_full_supported wiring
# ---------------------------------------------------------------------------


def test_prompt_hints_song_full_supported_telegram_vs_qq(settings: Any, message: Message) -> None:
    catalog = [
        {
            "title": "夜曲",
            "duration_sec": 48.0,
            "full_available": True,
            "full_duration_sec": 225,
            "sections": ["主歌1 0:04-0:44", "副歌1 1:13-2:03", "桥段 2:40-3:10", "尾声 3:10-3:45"],
        }
    ]
    tg_msg = _make_tg_message()

    # Telegram with explicit song_full_supported=True
    wire_tg = assemble_chat_input(
        {"current_message": "唱完整版夜曲", "song_catalog": catalog, "song_full_supported": True},
        tg_msg,
        settings,
    )
    meta_tg = json.loads(
        re.search(r"<untrusted_user_input>(.*?)</untrusted_user_input>", wire_tg, re.S).group(1)
    )
    assert meta_tg["song_full_supported"] is True
    assert '"full"' in meta_tg["sing_song_hint"]
    assert "full_available=true" in meta_tg["sing_song_hint"]
    assert "sing_segment" in meta_tg["sing_song_hint"]
    assert "1:13-2:03" in meta_tg["sing_song_hint"]
    assert "切勿填" not in meta_tg["sing_song_hint"]

    # QQ / OneBot with song_full_supported=False
    wire_qq = assemble_chat_input(
        {"current_message": "唱完整版夜曲", "song_catalog": catalog, "song_full_supported": False},
        message,
        settings,
    )
    meta_qq = json.loads(
        re.search(r"<untrusted_user_input>(.*?)</untrusted_user_input>", wire_qq, re.S).group(1)
    )
    assert meta_qq["song_full_supported"] is False
    assert "60秒" in meta_qq["sing_song_hint"]
    assert '切勿填 "full"' in meta_qq["sing_song_hint"]
    assert "主歌1" in meta_qq["sing_song_hint"]

    # Implicit platform inference when song_full_supported is omitted from payload
    wire_tg_inferred = assemble_chat_input(
        {"current_message": "hi", "song_catalog": catalog}, tg_msg, settings
    )
    meta_tg_inf = json.loads(
        re.search(
            r"<untrusted_user_input>(.*?)</untrusted_user_input>", wire_tg_inferred, re.S
        ).group(1)
    )
    assert meta_tg_inf["song_full_supported"] is True


async def test_service_turn_sets_song_full_supported_and_propagates_sing_segment(
    settings: Any, store: Any, message: Message
) -> None:
    s = _song_settings(
        settings,
        social_owner_bindings={"telegram": OwnerBinding(bot_id=BOT_ID, user_id=OWNER_UID)},
    )
    wire = _OneBotWire()
    tg_mod = _FakeTelegramChatModule()

    class _SingSegmentGateway(FakeGateway):
        async def generate(self, payload: dict[str, Any], subject: str, **kwargs: Any) -> str:
            self.calls.append(("generate", dict(payload), subject, {}))
            seg = "full" if payload.get("song_full_supported") else "副歌1"
            return _action_json(bubbles=["我来唱啦~"], sing_song="夜曲", sing_segment=seg)

    gw = _SingSegmentGateway()
    async with httpx.AsyncClient() as http:
        svc = Service(s, store, gw, FakeBili(), Sender(s, http, wire), http=http)
        svc.modules.register(tg_mod)  # type: ignore[arg-type]

        calls: list[dict[str, Any]] = []

        class _StubSongLib:
            titles = ("夜曲",)

            def catalog_entries(self) -> list[dict[str, Any]]:
                return [
                    {
                        "title": "夜曲",
                        "duration_sec": 48.0,
                        "full_available": True,
                        "full_duration_sec": 225,
                        "sections": ["主歌1 0:04-0:44", "副歌1 1:13-2:03"],
                    }
                ]

            async def load_for_delivery(
                self,
                title: str,
                *,
                preferred_fmt: str = "mp3",
                segment: str | None = None,
                allow_full: bool = False,
            ) -> tuple[bytes, str, str, int, str]:
                calls.append(
                    {
                        "title": title,
                        "preferred_fmt": preferred_fmt,
                        "segment": segment,
                        "allow_full": allow_full,
                    }
                )
                label = "完整版" if (segment == "full" and allow_full) else (segment or "")
                disp = f"{title}（{label}）" if label else title
                dur = 225_000 if (segment == "full" and allow_full) else 48_000
                return FAKE_MP3, "mp3", "audio/mpeg", dur, disp

        svc.songs = _StubSongLib()  # type: ignore[assignment]
        await svc.world_state.initialize()
        try:
            # 1) QQ turn -> song_full_supported=False, allow_full=False, display_title ack
            qq_msg = message.model_copy(update={"event_id": "qq-seg-1", "text": "唱夜曲副歌1"})
            assert await svc.accept(qq_msg) == "accepted"
            job = await store.claim()
            assert job is not None
            await svc.process(job)
            qq_payload = next(c[1] for c in gw.calls if c[0] == "generate")
            assert qq_payload["song_full_supported"] is False
            assert await svc.deliver_once()
            assert calls[-1] == {
                "title": "夜曲",
                "preferred_fmt": "mp3",
                "segment": "副歌1",
                "allow_full": False,
            }
            snap_qq = await svc.sessions.snapshot(qq_msg)
            assert snap_qq["recent_messages"][-1]["text"] == "[唱歌：《夜曲（副歌1）》]"

            # 2) Telegram turn -> song_full_supported=True, preferred_fmt="mp3", allow_full=True
            gw.calls.clear()
            tg_msg = _make_tg_message(event_id="tg-seg-1", text="唱完整版夜曲")
            assert await svc.accept(tg_msg) == "accepted"
            job_tg = await store.claim()
            assert job_tg is not None
            await svc.process(job_tg)
            tg_payload = next(c[1] for c in gw.calls if c[0] == "generate")
            assert tg_payload["song_full_supported"] is True
            assert await svc.deliver_once()
            assert calls[-1] == {
                "title": "夜曲",
                "preferred_fmt": "mp3",
                "segment": "full",
                "allow_full": True,
            }
            assert len(tg_mod.sent_voices) == 1
            assert tg_mod.sent_voices[0]["fmt"] == "mp3"
            assert tg_mod.sent_voices[0]["mime_type"] == "audio/mpeg"
            assert tg_mod.sent_voices[0]["title"] == "夜曲（完整版）"
            snap_tg = await svc.sessions.snapshot(tg_msg)
            assert snap_tg["recent_messages"][-1]["text"] == "[唱歌：《夜曲（完整版）》]"
        finally:
            await svc.stop()


# ---------------------------------------------------------------------------
# 3. Outgoing song delivery: legacy stub compat, JIT proactive & TTS vs song fmt
# ---------------------------------------------------------------------------


async def test_outgoing_legacy_stub_compat_jit_and_telegram_tts_vs_song(
    settings: Any, store: Any, message: Message
) -> None:
    s = _song_settings(
        settings,
        voice_gateway_url="http://127.0.0.1:12145",
        voice_gateway_token=SecretStr("vg-token-1234567890"),
        social_owner_bindings={"telegram": OwnerBinding(bot_id=BOT_ID, user_id=OWNER_UID)},
    )
    tg_mod = _FakeTelegramChatModule()
    wire = _OneBotWire()
    assert platform_supports_full_song(_make_tg_message()) is True
    assert platform_supports_full_song(message) is False

    async with httpx.AsyncClient() as http:
        svc = Service(s, store, FakeGateway(), FakeBili(), Sender(s, http, wire), http=http)
        svc.modules.register(tg_mod)  # type: ignore[arg-type]

        # Legacy stub accepting ONLY preferred_fmt (no segment / allow_full kwargs)
        legacy_calls: list[tuple[str, str]] = []

        class _LegacySongLib:
            titles = ("小星星",)

            async def load_for_delivery(
                self, title: str, *, preferred_fmt: str = "mp3"
            ) -> tuple[bytes, str, str, int, str]:
                legacy_calls.append((title, preferred_fmt))
                return FAKE_MP3, "mp3", "audio/mpeg", 10_000, title

        svc.songs = _LegacySongLib()  # type: ignore[assignment]
        await svc.world_state.initialize()
        try:
            tg_msg = _make_tg_message(event_id="tg-legacy-1")
            await svc.store.enqueue_reply(
                "job-legacy-song",
                tg_msg,
                "",
                session_epoch=0,
                actions={
                    "abstain": False,
                    "bubbles": [""],
                    "anchor": {"reply_id": None, "mentions": []},
                    "sticker": {"label": None, "timing": "after_text"},
                    "image_digest": None,
                    "watermark": 0,
                    "public": False,
                    "sing_song": "小星星",
                    "sing_segment": "full",
                    "explicit_voice": True,
                },
            )
            assert await deliver_actions(svc, await svc.store.claim_reply())
            assert legacy_calls == [("小星星", "mp3")]
            assert tg_mod.sent_voices[-1]["fmt"] == "mp3"
            assert tg_mod.sent_voices[-1]["title"] == "小星星"

            # TTS voice note (is_song=False) on Telegram STILL uses ogg_opus!
            synth_fmts: list[str] = []

            async def _fake_tts(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                synth_fmts.append(body["output_format"])
                return httpx.Response(
                    200,
                    content=FAKE_OGG,
                    headers={
                        "content-type": "audio/ogg",
                        "x-audio-format": "ogg_opus",
                        "x-audio-duration-ms": "1800",
                    },
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(_fake_tts)) as tts_http:
                svc.voice_reply = VoiceReplyClient(s, http=tts_http)
                await svc.store.enqueue_reply(
                    "job-tg-tts",
                    tg_msg,
                    "",
                    session_epoch=0,
                    actions={
                        "abstain": False,
                        "bubbles": [""],
                        "anchor": {"reply_id": None, "mentions": []},
                        "sticker": {"label": None, "timing": "after_text"},
                        "image_digest": None,
                        "watermark": 0,
                        "public": False,
                        "voice_text": "早安喵",
                        "explicit_voice": True,
                    },
                )
                assert await deliver_actions(svc, await svc.store.claim_reply())
                assert synth_fmts == ["ogg_opus"]
                assert tg_mod.sent_voices[-1]["fmt"] == "ogg_opus"
                assert tg_mod.sent_voices[-1]["title"] is None

            # deliver_proactive_jit threads sing_segment cleanly
            jit_calls: list[dict[str, Any]] = []

            class _SegSongLib:
                titles = ("夜曲",)

                async def load_for_delivery(
                    self,
                    title: str,
                    *,
                    preferred_fmt: str = "mp3",
                    segment: str | None = None,
                    allow_full: bool = False,
                ) -> tuple[bytes, str, str, int, str]:
                    jit_calls.append(
                        {
                            "title": title,
                            "preferred_fmt": preferred_fmt,
                            "segment": segment,
                            "allow_full": allow_full,
                        }
                    )
                    return FAKE_MP3, "mp3", "audio/mpeg", 45_000, f"{title}（{segment}）"

            svc.songs = _SegSongLib()  # type: ignore[assignment]
            svc.voice_reply._last_sent.clear()
            jit_res = await deliver_proactive_jit(
                svc,
                message,
                _action_json(bubbles=[""], sing_song="夜曲", sing_segment="桥段"),
                reply_id="jit:song-segment",
            )
            assert jit_res["status"] == "sent"
            assert jit_calls == [
                {
                    "title": "夜曲",
                    "preferred_fmt": "mp3",
                    "segment": "桥段",
                    "allow_full": False,
                }
            ]
        finally:
            await svc.stop()


# ---------------------------------------------------------------------------
# 4. PluginBus proxy 25 MiB song blob cap, Telegram delivery caps & tg_api timeout
# ---------------------------------------------------------------------------


async def test_proxy_and_telegram_delivery_25mib_song_vs_2mib_voice_limits() -> None:
    assert _MAX_PLUGIN_SONG_BLOB_BYTES == 25 * 1024 * 1024
    assert _MAX_OUTBOUND_SONG_BYTES == 25 * 1024 * 1024
    assert _MAX_OUTBOUND_VOICE_BYTES == 2 * 1024 * 1024

    prep_calls: list[dict[str, Any]] = []
    rpc_calls: list[tuple[str, dict[str, Any], float | None]] = []

    class _FakeBus:
        rpc_timeout = 15.0
        uncertain_deliveries: list[str] = []

        def _max_frame_bytes(self) -> int:
            return 256 * 1024

        async def _prepare_request_blob(
            self,
            _session: Any,
            raw_bytes: bytes,
            *,
            rpc_params: dict[str, Any],
            blob_mime_type: str,
            blob_filename: str,
            req_cap: int,
            deadline: float,
        ) -> tuple[dict[str, Any], str]:
            prep_calls.append(
                {
                    "len": len(raw_bytes),
                    "mime": blob_mime_type,
                    "filename": blob_filename,
                    "req_cap": req_cap,
                    "rem": deadline - asyncio.get_running_loop().time(),
                }
            )
            return {"encoding": "chunked", "transfer_id": "a" * 32}, "a" * 32

        async def _rpc(
            self,
            _session: Any,
            method: str,
            params: dict[str, Any],
            *,
            timeout: float | None = None,  # noqa: ASYNC109
            delivery_id: str | None = None,
        ) -> dict[str, Any]:
            _ = delivery_id
            rpc_calls.append((method, dict(params), timeout))
            return {"ok": True, "result": {"message_id": "9001"}}

    async def _noop(*_a: Any, **_kw: Any) -> Any:
        return ""

    kernel = PluginKernel()
    fiber = PluginFiber("telegram")
    session = _PluginSession(
        plugin_id="telegram",
        receive=_noop,
        send=_noop,
        close=_noop,
        source_ip="127.0.0.1",
        fiber=fiber,
        ctx=PluginContext(fiber, kernel),
        scopes=frozenset({"chat", "media"}),
        node_region="KR",
        connected_at=0.0,
        last_seen_at=0.0,
        ready=True,
    )
    proxy = RemoteModuleProxy(
        None,
        _FakeBus(),  # type: ignore[arg-type]
        session,
        plugin_id="telegram",
        display_name="Telegram",
        description="Telegram",
        node_region="KR",
        scopes=frozenset({"chat", "media"}),
        chat_platforms=("telegram",),
        thinking_scenes=(),
        actions=(),
        capabilities=("voice", "voice_blob"),
    )
    tg_msg = _make_tg_message()

    # TTS voice > 2 MiB rejected conservatively
    with pytest.raises(Rejected, match="voice_payload_too_large"):
        await proxy.send_voice(
            tg_msg,
            b"OggS" + b"\x00" * (2 * 1024 * 1024),
            fmt="ogg_opus",
            mime_type="audio/ogg",
        )

    # Song 18 MiB (> old 15 MiB cap, <= 25 MiB cap) allowed via chunked blob
    song_18m = b"ID3" + b"\x00" * (18 * 1024 * 1024)
    msg_id = await proxy.send_voice(
        tg_msg,
        song_18m,
        fmt="mp3",
        mime_type="audio/mpeg",
        duration_ms=260_000,
        title="夜曲（完整版）",
    )
    assert msg_id == "9001"
    assert prep_calls[-1]["req_cap"] == 25 * 1024 * 1024
    assert prep_calls[-1]["filename"] == "夜曲(完整版).mp3"
    assert prep_calls[-1]["rem"] >= 140.0
    assert rpc_calls[-1][1]["kind_hint"] == "song"
    assert rpc_calls[-1][1]["format"] == "mp3"

    # Timestamped & quoted song titles sanitize unsafe filename characters in proxy.py
    chunk_mp3 = b"ID3" + b"\x00" * (300 * 1024)
    await proxy.send_voice(
        tg_msg,
        chunk_mp3,
        fmt="mp3",
        mime_type="audio/mpeg",
        duration_ms=50_000,
        title='晴天（1:13-2:03）"live"',
    )
    sanitized_proxy_fname = prep_calls[-1]["filename"]
    assert sanitized_proxy_fname.endswith(".mp3")
    for bad_ch in (":", '"', "<", ">", "|", "?", "*", "/", "\\"):
        assert bad_ch not in sanitized_proxy_fname
    assert rpc_calls[-1][1]["title"] == '晴天(1:13-2:03)"live"'

    # Song > 25 MiB rejected cleanly
    with pytest.raises(Rejected, match="voice_payload_too_large"):
        await proxy.send_voice(
            tg_msg,
            b"ID3" + b"\x00" * (25 * 1024 * 1024),
            fmt="mp3",
            mime_type="audio/mpeg",
            title="超大歌曲",
        )

    # Telegram plugin handle_voice_delivery enforces 2 MiB voice vs 25 MiB song
    sent_audios: list[dict[str, Any]] = []

    class _CaptureApi:
        async def send_audio(self, chat_id: str, audio_bytes: bytes, **kwargs: Any) -> str:
            sent_audios.append({"chat_id": chat_id, "len": len(audio_bytes), **kwargs})
            return "701"

        async def send_voice(self, chat_id: str, audio_bytes: bytes, **kwargs: Any) -> str:
            _ = (chat_id, audio_bytes)
            return "702"

        async def close(self) -> None:
            return None

    plugin = TelegramPlugin(
        ws_url="ws://127.0.0.1:12141/ws/plugin",
        token="tok",
        bot_token=BOT_TOKEN,
        owner_user_id=OWNER_UID,
        api=_CaptureApi(),  # type: ignore[arg-type]
        enable_polling=False,
    )
    plugin.bot_id = BOT_ID

    # Voice > 2 MiB rejected
    with pytest.raises(PluginRpcError) as exc_voice:
        await handle_voice_delivery(
            plugin,
            {
                "platform": "telegram",
                "kind": "private",
                "conversation_id": OWNER_UID,
                "user_id": OWNER_UID,
                "format": "ogg_opus",
                "blob": b"OggS" + b"\x00" * (2 * 1024 * 1024),
            },
        )
    assert exc_voice.value.code == "voice_payload_too_large"

    # Song 18 MiB accepted and routed to send_audio with audio/mpeg
    res_song = await handle_voice_delivery(
        plugin,
        {
            "platform": "telegram",
            "kind": "private",
            "conversation_id": OWNER_UID,
            "user_id": OWNER_UID,
            "format": "mp3",
            "title": "夜曲（完整版）",
            "duration_ms": 260_000,
            "blob": song_18m,
        },
    )
    assert res_song == {"message_id": "701"}
    assert sent_audios[-1]["len"] == len(song_18m)
    assert sent_audios[-1]["mime_type"] == "audio/mpeg"
    assert sent_audios[-1]["filename"] == "夜曲（完整版）.mp3"
    assert sent_audios[-1]["title"] == "夜曲（完整版）"

    # Chunked blob_meta filename with raw colons & quotes is sanitized in delivery.py
    await handle_voice_delivery(
        plugin,
        {
            "platform": "telegram",
            "kind": "private",
            "conversation_id": OWNER_UID,
            "user_id": OWNER_UID,
            "format": "mp3",
            "title": '晴天（1:13-2:03）"live"',
            "duration_ms": 50_000,
            "blob": chunk_mp3,
            "blob_meta": {"filename": '晴天（1:13-2:03）"live".mp3'},
        },
    )
    sanitized_tg_fname = sent_audios[-1]["filename"]
    assert sanitized_tg_fname.endswith(".mp3")
    for bad_ch in (":", '"', "<", ">", "|", "?", "*", "/", "\\"):
        assert bad_ch not in sanitized_tg_fname
    assert sent_audios[-1]["title"] == '晴天（1:13-2:03）"live"'

    # Song > 25 MiB rejected
    with pytest.raises(PluginRpcError) as exc_song:
        await handle_voice_delivery(
            plugin,
            {
                "platform": "telegram",
                "kind": "private",
                "conversation_id": OWNER_UID,
                "user_id": OWNER_UID,
                "format": "mp3",
                "title": "太大了",
                "blob": b"ID3" + b"\x00" * (25 * 1024 * 1024),
            },
        )
    assert exc_song.value.code == "voice_payload_too_large"


async def test_tg_api_send_audio_timeout_at_least_90s() -> None:
    seen_timeouts: list[float] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        timeout_ext = request.extensions.get("timeout", {})
        if isinstance(timeout_ext, dict):
            vals = [float(v) for v in timeout_ext.values() if isinstance(v, int | float)]
            if vals:
                seen_timeouts.append(max(vals))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 555}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http:
        api = TelegramBotApi(BOT_TOKEN, http=http)
        mid = await api.send_audio(
            OWNER_UID,
            FAKE_MP3,
            filename="夜曲（完整版）.mp3",
            mime_type="audio/mpeg",
            title="夜曲（完整版）",
            duration=225,
        )
        assert mid == "555"
        assert seen_timeouts and seen_timeouts[-1] >= 90.0


# ---------------------------------------------------------------------------
# 5. /唱 and /歌单 slash commands: parsing, permissions, QQ vs Telegram E2E
# ---------------------------------------------------------------------------


def test_parse_sing_command_args() -> None:
    titles = ("晴天", "Lemon Tree", "夜曲")
    assert _parse_sing_command_args("", titles) == ("", None)
    assert _parse_sing_command_args("晴天", titles) == ("晴天", None)
    assert _parse_sing_command_args("晴天 完整版", titles) == ("晴天", "完整版")
    assert _parse_sing_command_args("晴天 副歌1", titles) == ("晴天", "副歌1")
    assert _parse_sing_command_args("晴天 1:13-2:03", titles) == ("晴天", "1:13-2:03")
    assert _parse_sing_command_args("《夜曲》 桥段", titles) == ("夜曲", "桥段")
    assert _parse_sing_command_args("Lemon Tree", titles) == ("Lemon Tree", None)
    assert _parse_sing_command_args("lemon tree 完整版", titles) == ("Lemon Tree", "完整版")
    assert _parse_sing_command_args('"Lemon Tree" 1:13-2:03', titles) == (
        "Lemon Tree",
        "1:13-2:03",
    )
    assert _parse_sing_command_args("晴天 segment=尾声", titles) == ("晴天", "尾声")
    assert _parse_sing_command_args("不存在的歌 完整版", titles) == ("不存在的歌", "完整版")
    assert _parse_sing_command_args("不存在的歌 整首", titles) == ("不存在的歌", "整首")
    assert _parse_sing_command_args("不存在的歌 整首歌", titles) == ("不存在的歌", "整首歌")
    assert _parse_sing_command_args("不存在的歌 前奏", titles) == ("不存在的歌", "前奏")
    assert _parse_sing_command_args("不存在的歌 尾奏", titles) == ("不存在的歌", "尾奏")
    assert _parse_sing_command_args("不存在的歌 高潮段", titles) == ("不存在的歌", "高潮段")
    assert _parse_sing_command_args("不存在的歌 1：13～2：03", titles) == (
        "不存在的歌",
        "1:13~2:03",
    )
    assert _parse_sing_command_args("不存在的歌 1:13到2:03", titles) == ("不存在的歌", "1:13到2:03")
    assert _parse_sing_command_args("不存在的歌 1:13至2:03", titles) == ("不存在的歌", "1:13至2:03")


async def test_sing_and_song_list_commands_qq_and_telegram_e2e(
    settings: Any, store: Any, message: Message
) -> None:
    s = _song_settings(
        settings,
        social_owner_bindings={"telegram": OwnerBinding(bot_id=BOT_ID, user_id=OWNER_UID)},
    )
    wire = _OneBotWire()
    tg_mod = _FakeTelegramChatModule()
    delivery_calls: list[dict[str, Any]] = []

    class _StubSongLib:
        titles = ("晴天", "Lemon Tree")

        def catalog_entries(self) -> list[dict[str, Any]]:
            return [
                {
                    "title": "晴天",
                    "artist": "周杰伦",
                    "duration_sec": 48.0,
                    "full_available": True,
                    "full_duration_sec": 269,
                    "sections": ["主歌1 0:04-0:44", "副歌1 1:13-2:03"],
                },
                {
                    "title": "Lemon Tree",
                    "duration_sec": 45.0,
                    "full_available": False,
                },
            ]

        async def get_entry_by_title(self, title: str) -> dict[str, Any] | None:
            if title == "晴天":
                return {"title": "晴天", "full_backed": True}
            if title == "Lemon Tree":
                return {"title": "Lemon Tree", "full_backed": False}
            return None

        async def load_for_delivery(
            self,
            title: str,
            *,
            preferred_fmt: str = "mp3",
            segment: str | None = None,
            allow_full: bool = False,
        ) -> tuple[bytes, str, str, int, str]:
            delivery_calls.append(
                {
                    "title": title,
                    "preferred_fmt": preferred_fmt,
                    "segment": segment,
                    "allow_full": allow_full,
                }
            )
            if segment == "完整版" and allow_full and title == "晴天":
                return FAKE_MP3, "mp3", "audio/mpeg", 269_000, f"{title}（完整版）"
            if segment and segment not in {"完整版", "full"}:
                return FAKE_MP3, "mp3", "audio/mpeg", 50_000, f"{title}（{segment}）"
            return FAKE_MP3, "mp3", "audio/mpeg", 48_000, title

    async with httpx.AsyncClient() as http:
        svc = Service(s, store, FakeGateway(), FakeBili(), Sender(s, http, wire), http=http)
        svc.modules.register(tg_mod)  # type: ignore[arg-type]
        svc.songs = _StubSongLib()  # type: ignore[assignment]
        await svc.world_state.initialize()
        try:
            # 1) /歌单 on Telegram vs QQ
            tg_list = await svc.command(_make_tg_message(text="/歌单"))
            assert tg_list is not None
            assert "《晴天》" in tg_list and "完整版 4:29" in tg_list and "主歌1" in tg_list
            assert "[完整版|段落名|起始-结束]" in tg_list

            qq_list = await handle_song_list_command(svc, message, "")
            assert "《晴天》" in qq_list and "60 秒" in qq_list

            # 2) Usage & unknown song
            usage = await handle_sing_command(svc, message, "")
            assert "用法：/唱" in usage and not isinstance(usage, SingCommandReply)
            not_found = await handle_sing_command(svc, message, "不存在的歌 副歌1")
            assert "还没找到《不存在的歌》" in not_found

            # 3) Telegram E2E: /唱 晴天 完整版 -> MP3 full song delivered via sendAudio
            tg_cmd = _make_tg_message(event_id="tg-cmd-full", text="/唱 晴天 完整版")
            assert await svc.accept(tg_cmd) == "accepted"
            job = await store.claim()
            assert job is not None
            await svc.process(job)
            assert await svc.deliver_once()
            assert delivery_calls[-1] == {
                "title": "晴天",
                "preferred_fmt": "mp3",
                "segment": "完整版",
                "allow_full": True,
            }
            assert len(tg_mod.sent_chats) == 0  # pure audio delivery, no extra text
            assert len(tg_mod.sent_voices) == 1
            assert tg_mod.sent_voices[0]["fmt"] == "mp3"
            assert tg_mod.sent_voices[0]["title"] == "晴天（完整版）"

            # 4) QQ E2E: /唱 晴天 完整版 -> 60s notice + chorus fallback (allow_full=False)
            qq_full = message.model_copy(
                update={"event_id": "qq-cmd-full", "text": "/唱 晴天 完整版"}
            )
            assert await svc.accept(qq_full) == "accepted"
            job_qf = await store.claim()
            assert job_qf is not None
            await svc.process(job_qf)
            assert await svc.deliver_once()
            assert delivery_calls[-1] == {
                "title": "晴天",
                "preferred_fmt": "mp3",
                "segment": "完整版",
                "allow_full": False,
            }
            assert wire.calls[-2][1]["message"][0]["type"] == "text"
            assert "60 秒" in wire.calls[-2][1]["message"][0]["data"]["text"]
            assert wire.calls[-1][1]["message"][0]["type"] == "record"

            # 4b) QQ /唱 晴天 整首 & 整首歌 also emit the 60s cap notice
            for full_alias in ("整首", "整首歌"):
                qq_alias_res = await svc.command(
                    message.model_copy(
                        update={
                            "event_id": f"qq-cmd-{full_alias}",
                            "text": f"/唱 晴天 {full_alias}",
                        }
                    )
                )
                assert isinstance(qq_alias_res, SingCommandReply)
                assert qq_alias_res.sing_song == "晴天"
                assert qq_alias_res.sing_segment == full_alias
                assert qq_alias_res.allow_full is False
                assert "60 秒" in qq_alias_res.bubbles[0]

            # 5) QQ E2E: /唱 晴天 1:13-2:03 -> pure audio clip, records display_title in session
            calls_before = len(wire.calls)
            qq_range = message.model_copy(
                update={"event_id": "qq-cmd-range", "text": "/唱 晴天 1:13-2:03"}
            )
            assert await svc.accept(qq_range) == "accepted"
            job_qr = await store.claim()
            assert job_qr is not None
            await svc.process(job_qr)
            assert await svc.deliver_once()
            assert delivery_calls[-1] == {
                "title": "晴天",
                "preferred_fmt": "mp3",
                "segment": "1:13-2:03",
                "allow_full": False,
            }
            assert len(wire.calls) == calls_before + 1
            assert wire.calls[-1][1]["message"][0]["type"] == "record"
            snap = await svc.sessions.snapshot(qq_range)
            assert snap["recent_messages"][-1]["text"] == "[唱歌：《晴天（1:13-2:03）》]"

            # 6) Telegram /唱 Lemon Tree 完整版 (when full_backed=False) gives friendly notice
            tg_no_full = await svc.command(_make_tg_message(text="/唱 Lemon Tree 完整版"))
            assert isinstance(tg_no_full, SingCommandReply)
            assert tg_no_full.sing_song == "Lemon Tree"
            assert tg_no_full.sing_segment == "完整版"
            assert tg_no_full.allow_full is True
            assert "还没存完整版" in tg_no_full.bubbles[0]

            # 7) Direct audio message never triggers /唱 command
            voice_msg = message.model_copy(
                update={
                    "text": "/唱 晴天",
                    "audios": [AudioRef(file="voice.amr", origin="当前消息")],
                }
            )
            assert await svc.command(voice_msg) is None

            # 8) Non-owner in group blocked during cooldown & cold affection tier
            grp_member = message.model_copy(
                update={
                    "event_id": "grp-m1",
                    "user_id": "30000",
                    "kind": "group",
                    "conversation_id": "40000",
                    "text": "/唱 晴天 副歌1",
                }
            )
            svc.voice_reply.note_sent(svc.store.session_scope(grp_member))
            cd_reply = await svc.command(grp_member)
            assert cd_reply is not None and not isinstance(cd_reply, SingCommandReply)
            assert "喘口气" in cd_reply

            svc.voice_reply._last_sent.clear()
            aff = store.runtime.affection
            await aff.initialize()
            await aff.set_config(AffectionConfig(enabled=True))
            await aff.set_user_score("30000", 20, reason="test_cold_sing")
            cold_reply = await svc.command(grp_member)
            assert cold_reply is not None and not isinstance(cold_reply, SingCommandReply)
            assert "不太想唱歌" in cold_reply
        finally:
            await svc.stop()


# ---------------------------------------------------------------------------
# 6. End-to-end integration with real SongLibrary full-track & section delivery
# ---------------------------------------------------------------------------


async def test_real_song_library_full_and_section_delivery_e2e(
    settings: Any, store: Any, message: Message, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify real SongLibrary.load_for_delivery integrates cleanly through outgoing.py."""
    s = _song_settings(
        settings,
        social_owner_bindings={"telegram": OwnerBinding(bot_id=BOT_ID, user_id=OWNER_UID)},
    )
    tg_mod = _FakeTelegramChatModule()
    wire = _OneBotWire()
    full_mp3_bytes = b"ID3\x03\x00\x00\x00\x00\x00\x00" + (b"\xff\xfb\x90\x00" * 512)
    chorus_mp3_bytes = b"ID3\x03\x00\x00\x00\x00\x00\x00" + (b"\xff\xfb\x90\x00" * 128)
    sliced_mp3_bytes = b"ID3\x03\x00\x00\x00\x00\x00\x00" + (b"\xff\xfb\x90\x00" * 96)

    class _FakeSongDrive:
        def configured(self) -> bool:
            return True

        async def download_song(self, file_id: str, *, max_bytes: int | None = None) -> bytes:
            _ = max_bytes
            if file_id == "driveFullId1234567890":
                return full_mp3_bytes
            if file_id == "driveChorusId12345678":
                return chorus_mp3_bytes
            raise Rejected("song_drive_not_found")

    async def _fake_probe(*_a: Any, **_kw: Any) -> int:
        return 210_000

    async def _fake_slice(*_a: Any, **_kw: Any) -> tuple[bytes, int]:
        return sliced_mp3_bytes, 40_000

    monkeypatch.setattr("hakimi.songs.probe_audio_duration_ms", _fake_probe)
    monkeypatch.setattr("hakimi.songs.slice_song_clip", _fake_slice)

    async with httpx.AsyncClient() as http:
        svc = Service(s, store, FakeGateway(), FakeBili(), Sender(s, http, wire), http=http)
        svc.modules.register(tg_mod)  # type: ignore[arg-type]
        svc.songs.drive = _FakeSongDrive()
        await svc.world_state.initialize()
        await svc.songs.initialize()
        entry = await svc.songs.register_colab_cover(
            title="枝垂桜",
            artist="测试",
            digest=hashlib.sha256(chorus_mp3_bytes).hexdigest(),
            byte_size=len(chorus_mp3_bytes),
            chorus_bytes=chorus_mp3_bytes,
            duration_ms=48_000,
            drive_chorus_id="driveChorusId12345678",
            drive_full_id="driveFullId1234567890",
            active_engine="yingmusic_svc",
        )
        await svc.songs.update_sections(
            entry["id"],
            [
                {"name": "主歌1", "start_sec": 4.0, "end_sec": 44.0},
                {"name": "副歌1", "start_sec": 73.0, "end_sec": 123.0},
            ],
            full_duration_ms=210_000,
        )
        try:
            # 1) Telegram full-length delivery
            tg_msg = _make_tg_message(event_id="tg-real-full", text="/唱 枝垂桜 完整版")
            assert await svc.accept(tg_msg) == "accepted"
            await svc.process(await store.claim())
            assert await svc.deliver_once()
            assert tg_mod.sent_voices[-1]["bytes"] == full_mp3_bytes
            assert tg_mod.sent_voices[-1]["fmt"] == "mp3"
            assert tg_mod.sent_voices[-1]["title"] == "枝垂桜（完整版）"
            assert tg_mod.sent_voices[-1]["duration_ms"] == 210_000

            # 2) QQ section delivery
            qq_msg = message.model_copy(
                update={"event_id": "qq-real-sec", "text": "/唱 枝垂桜 主歌1"}
            )
            assert await svc.accept(qq_msg) == "accepted"
            await svc.process(await store.claim())
            assert await svc.deliver_once()
            rec_file = wire.calls[-1][1]["message"][0]["data"]["file"]
            assert base64.b64decode(rec_file[9:]) == sliced_mp3_bytes
            snap = await svc.sessions.snapshot(qq_msg)
            assert snap["recent_messages"][-1]["text"] == "[唱歌：《枝垂桜（主歌1）》]"
        finally:
            await svc.stop()
