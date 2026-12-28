"""ACK-only multi-bubble delivery, platform capability registry, and conservative recall safety."""

from __future__ import annotations

import asyncio
import base64
import binascii
import random
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

from .bot_server import is_persona_owner
from .doodle import record_doodle_attempt, render_doodle_async
from .memes import explicit_meme_request
from .models import Message, delivery_guard
from .modules.adapters import farewell_send_bypass
from .outbound_actions import (
    bubble_segments,
    emoji_like_to_unicode,
    parse_actions,
    valid_receipt,
)
from .output_links import filter_reply_links
from .platform_hooks import get_platform_hooks
from .runtime_services import (
    RuntimeServices,
    format_service_output,
    has_attr,
    opt_attr,
    service_identity,
    service_memes,
    service_resonance,
    service_secrets,
    service_sender,
    service_songs,
    service_voice_reply,
    service_world_state,
    world_clock,
)
from .security import Rejected, authorize, configured_secrets, safe_output
from .session_manager import session_epoch
from .social import chat_module, confirmed_message_id
from .text_card import render_card_async, should_render_rich_card
from .vector_codec import supports_kwarg

_MAX_MEDIA_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_MEDIA_B64_CHARS = 7 * 1024 * 1024
_MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
_NUMERIC_EVENT_ID_RE = re.compile(r"-?[0-9]{1,30}")
_accepts_kwarg = supports_kwarg

PRE_DISPATCH_REJECTED = frozenset(
    {
        "onebot_disconnected",
        "onebot_not_dispatched",
        "onebot_unavailable",
        "plugin_disconnected",
        "plugin_not_dispatched",
        "module_disabled",
        "delivery_not_authorized",
        "reply_expired",
    }
)

_VOICE_PRE_DISPATCH_FALLBACK = frozenset(
    {"voice_payload_too_large", "voice_not_supported", "invalid_voice_audio"}
)
_SONG_FALLBACK_ERRORS = frozenset(
    {
        "song_unavailable",
        "song_not_found",
        "song_transcode_failed",
        "song_full_unavailable",
        "invalid_song_clip",
    }
)
_DOODLE_FALLBACK_ERRORS = frozenset(
    {
        "doc_render_remote_unavailable",
        "doodle_spec_invalid",
        "doodle_too_large",
        "render_failed",
        "image_delivery_forbidden",
        "invalid_media_image",
        "media_payload_too_large",
    }
)


# ---------------------------------------------------------------------------
# Declarative platform capability registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlatformCapabilitySpec:
    """Declarative capability specification for one outbound platform feature."""

    onebot_sender_attr: str
    module_flag_attr: str
    onebot_private_only: bool = False
    onebot_only: bool = False


PLATFORM_CAPABILITIES: dict[str, PlatformCapabilitySpec] = {
    "voice": PlatformCapabilitySpec("send_voice", "supports_voice"),
    "sticker": PlatformCapabilitySpec("send_meme", "supports_sticker"),
    "rich_card": PlatformCapabilitySpec("send_card", "supports_rich_card"),
    "document": PlatformCapabilitySpec("send_document", "supports_document"),
    "emoji_like": PlatformCapabilitySpec("send_emoji_like", "supports_emoji_like"),
    "typing": PlatformCapabilitySpec("typing", "supports_typing", onebot_private_only=True),
    "quick_ack": PlatformCapabilitySpec("quick_ack", "supports_quick_ack"),
    "poke": PlatformCapabilitySpec("send_poke", "", onebot_only=True),
}


def platform_supports(service: RuntimeServices | Any, message: Message, capability: str) -> bool:
    """Resolve whether ``message.platform`` supports ``capability`` using the registry."""
    spec = PLATFORM_CAPABILITIES[capability]
    if message.platform == "onebot":
        if spec.onebot_private_only and message.kind != "private":
            return False
        return has_attr(service_sender(service), spec.onebot_sender_attr)
    if message.platform == "qq" or spec.onebot_only:
        return False
    module = chat_module(service.s, message.platform)
    return bool(module is not None and opt_attr(module, spec.module_flag_attr, False))


def resolve_platform_voice_capability(
    service: RuntimeServices | Any,
    message: Message,
    *,
    allow_service_override: bool = True,
) -> tuple[bool, str]:
    """Return ``(supported, preferred_format)`` for outbound voice/song delivery."""
    if allow_service_override:
        cap_fn = opt_attr(service, "platform_voice_capability")
        if callable(cap_fn):
            return cap_fn(message)
    if message.platform == "onebot":
        return (platform_supports(service, message, "voice"), "mp3")
    if message.platform == "qq":
        return (False, "")
    module = chat_module(service.s, message.platform)
    return (
        bool(module is not None and opt_attr(module, "supports_voice", False)),
        str(opt_attr(module, "preferred_voice_format", "ogg_opus") or "ogg_opus"),
    )


def _resolve_platform_voice_capability(
    service: RuntimeServices | Any, message: Message
) -> tuple[bool, str]:
    return resolve_platform_voice_capability(service, message, allow_service_override=True)


def platform_supports_sticker(service: RuntimeServices | Any, message: Message) -> bool:
    return platform_supports(service, message, "sticker")


def platform_supports_rich_card(service: RuntimeServices | Any, message: Message) -> bool:
    return platform_supports(service, message, "rich_card")


def platform_supports_document(service: RuntimeServices | Any, message: Message) -> bool:
    return platform_supports(service, message, "document")


def platform_supports_emoji_like(service: RuntimeServices | Any, message: Message) -> bool:
    return platform_supports(service, message, "emoji_like")


def platform_supports_typing(service: RuntimeServices | Any, message: Message) -> bool:
    return platform_supports(service, message, "typing")


def platform_supports_quick_ack(service: RuntimeServices | Any, message: Message) -> bool:
    return platform_supports(service, message, "quick_ack")


def platform_supports_full_song(message: Message) -> bool:
    """Return True when the platform supports full-length audio delivery (Telegram sendAudio)."""
    return message.platform == "telegram"


def platform_supports_image(service: RuntimeServices | Any, message: Message) -> bool:
    """Return True when ``message.platform`` supports outbound image delivery (QQ/Telegram/etc)."""
    if message.platform == "onebot":
        return has_attr(service_sender(service), "send_meme")
    if message.platform == "qq":
        return False
    module = chat_module(service.s, message.platform)
    return bool(
        module is not None
        and (
            opt_attr(module, "supports_sticker", False)
            or opt_attr(module, "supports_rich_card", False)
        )
        and callable(opt_attr(module, "send_media"))
    )


# ---------------------------------------------------------------------------
# Shared platform dispatch & validation primitives
# ---------------------------------------------------------------------------


def numeric_reply_to_id(message: Message) -> str | None:
    """Return ``message.event_id`` when eligible as a numeric group reply anchor."""
    if (
        message.kind == "group"
        and isinstance(message.event_id, str)
        and _NUMERIC_EVENT_ID_RE.fullmatch(message.event_id)
    ):
        return message.event_id
    return None


def _make_module_validity_gate(
    service: RuntimeServices | Any,
    message: Message,
    before_send: Callable[[], Awaitable[bool]] | None,
) -> Callable[[], Awaitable[bool]]:
    async def still_valid() -> bool:
        return (
            (before_send is None or await before_send())
            and authorize(message, service.s)
            and time.time() <= message.reply_deadline(service.s.event_ttl_seconds)
        )

    return still_valid


def _detect_media_image_info(raw: bytes, *, as_sticker: bool) -> tuple[str, str] | None:
    prefix = "sticker" if as_sticker else "card"
    if raw.startswith(b"\xff\xd8\xff"):
        return ("image/jpeg", f"{prefix}.jpg")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image/png", f"{prefix}.png")
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return ("image/gif", f"{prefix}.gif")
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ("image/webp", f"{prefix}.webp")
    return None


def _decode_media_data_uri(data_b64_uri: str, *, as_sticker: bool) -> tuple[bytes, str, str]:
    if (
        not isinstance(data_b64_uri, str)
        or not data_b64_uri.startswith("base64://")
        or len(data_b64_uri) > _MAX_MEDIA_B64_CHARS
    ):
        raise Rejected("meme_delivery_forbidden")
    try:
        raw = base64.b64decode(data_b64_uri[9:], validate=True)
    except (ValueError, binascii.Error):
        raise Rejected("invalid_meme_image") from None
    if not raw or len(raw) > _MAX_MEDIA_IMAGE_BYTES:
        raise Rejected("invalid_meme_image")
    media_info = _detect_media_image_info(raw, as_sticker=as_sticker)
    if media_info is None:
        raise Rejected("invalid_meme_image")
    return raw, media_info[0], media_info[1]


async def send_platform_typing(service: RuntimeServices | Any, message: Message) -> None:
    if not platform_supports_typing(service, message) or not authorize(message, service.s):
        return
    if message.platform == "onebot":
        await service.sender.typing(message)
        return
    send_fn = opt_attr(chat_module(service.s, message.platform), "send_typing")
    if not callable(send_fn):
        return
    try:
        await send_fn(message)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass


async def send_platform_emoji_like(
    service: RuntimeServices | Any,
    message: Message,
    target_message_id: str,
    emoji_id: str,
    *,
    before_send=None,
) -> bool:
    if not target_message_id or not emoji_id or not platform_supports_emoji_like(service, message):
        return False
    if message.platform == "onebot":
        return bool(
            await service.sender.send_emoji_like(
                message, target_message_id, emoji_id, before_send=before_send
            )
        )
    send_fn = opt_attr(chat_module(service.s, message.platform), "send_emoji_like")
    emoji = emoji_like_to_unicode(emoji_id)
    if not callable(send_fn) or emoji is None:
        return False
    still_valid = _make_module_validity_gate(service, message, before_send)
    if not await still_valid():
        raise Rejected("reply_invalidated")
    kwargs: dict[str, Any] = {"before_send": still_valid}
    if supports_kwarg(send_fn, "emoji"):
        kwargs["emoji"] = emoji
    return bool(await send_fn(message, str(target_message_id), str(emoji_id), **kwargs))


async def send_platform_meme(
    service: RuntimeServices | Any,
    message: Message,
    data_b64_uri: str,
    *,
    before_send=None,
    as_sticker: bool = True,
    reply_to: str | None = None,
) -> dict:
    if message.platform == "onebot":
        sender = service_sender(service)
        if not has_attr(sender, "send_meme"):
            raise Rejected("meme_delivery_forbidden")
        kwargs: dict[str, Any] = {"before_send": before_send}
        if supports_kwarg(sender.send_meme, "as_sticker"):
            kwargs["as_sticker"] = as_sticker
        return await sender.send_meme(message, data_b64_uri, **kwargs)
    if message.platform == "qq":
        raise Rejected("meme_delivery_forbidden")
    module = chat_module(service.s, message.platform)
    cap_attr = "supports_sticker" if as_sticker else "supports_rich_card"
    if (
        module is None
        or not opt_attr(module, cap_attr, False)
        or not callable(opt_attr(module, "send_media"))
    ):
        raise Rejected("meme_delivery_forbidden")
    raw, mime_type, filename = _decode_media_data_uri(data_b64_uri, as_sticker=as_sticker)
    still_valid = _make_module_validity_gate(service, message, before_send)
    if not await still_valid():
        raise Rejected("reply_invalidated")
    send_kwargs: dict[str, Any] = {
        "kind": "sticker" if as_sticker else "card",
        "mime_type": mime_type,
        "filename": filename,
        "before_send": still_valid,
    }
    if (
        isinstance(reply_to, str)
        and reply_to.strip()
        and opt_attr(module, "supports_reply_anchor", False)
        and supports_kwarg(module.send_media, "reply_to")
    ):
        send_kwargs["reply_to"] = reply_to.strip()
    ident = await module.send_media(message, raw, **send_kwargs)
    return {"message_id": confirmed_message_id(ident)}


async def send_platform_image(
    service: RuntimeServices | Any,
    message: Message,
    image_bytes: bytes,
    *,
    mime_type: str = "image/png",
    filename: str = "image.png",
    reply_to: str | None = None,
    before_send=None,
    proactive: bool = False,
) -> dict:
    """Deliver raw image bytes via OneBot or an external chat module's `send_media`."""
    if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
        raise Rejected("invalid_media_image")
    raw = bytes(image_bytes)
    if len(raw) > _MAX_MEDIA_IMAGE_BYTES:
        raise Rejected("media_payload_too_large")
    media_info = _detect_media_image_info(raw, as_sticker=False)
    if media_info is None:
        raise Rejected("invalid_media_image")
    detected_mime, default_fname = media_info
    eff_mime = str(mime_type or "").strip() or detected_mime
    eff_filename = str(filename or "").strip() or default_fname

    if message.platform == "onebot":
        sender = service_sender(service)
        if not has_attr(sender, "send_meme"):
            raise Rejected("image_delivery_forbidden")
        data_uri = "base64://" + base64.b64encode(raw).decode("ascii")
        kwargs: dict[str, Any] = {"before_send": before_send}
        if supports_kwarg(sender.send_meme, "as_sticker"):
            kwargs["as_sticker"] = False
        if supports_kwarg(sender.send_meme, "proactive"):
            kwargs["proactive"] = proactive
        return await sender.send_meme(message, data_uri, **kwargs)
    if message.platform == "qq":
        raise Rejected("image_delivery_forbidden")
    module = chat_module(service.s, message.platform)
    if (
        module is None
        or not (
            opt_attr(module, "supports_sticker", False)
            or opt_attr(module, "supports_rich_card", False)
        )
        or not callable(opt_attr(module, "send_media"))
    ):
        raise Rejected("image_delivery_forbidden")

    async def still_valid() -> bool:
        return (
            (before_send is None or await before_send())
            and authorize(message, service.s)
            and (proactive or time.time() <= message.reply_deadline(service.s.event_ttl_seconds))
        )

    if not await still_valid():
        raise Rejected("reply_invalidated")
    send_kwargs: dict[str, Any] = {
        "kind": "image",
        "mime_type": eff_mime,
        "filename": eff_filename,
        "before_send": still_valid,
    }
    if (
        isinstance(reply_to, str)
        and reply_to.strip()
        and opt_attr(module, "supports_reply_anchor", False)
        and supports_kwarg(module.send_media, "reply_to")
    ):
        send_kwargs["reply_to"] = reply_to.strip()
    ident = await module.send_media(message, raw, **send_kwargs)
    return {"message_id": confirmed_message_id(ident)}


async def send_platform_document(
    service: RuntimeServices | Any,
    message: Message,
    file_bytes: bytes,
    *,
    filename: str,
    mime_type: str = "application/octet-stream",
    caption: str | None = None,
    reply_to: str | None = None,
    before_send=None,
    proactive: bool = False,
) -> dict:
    """Deliver a bounded document/file via OneBot or an external chat module's `send_document`."""
    if not isinstance(file_bytes, (bytes, bytearray)) or not file_bytes:
        raise Rejected("invalid_document")
    raw = bytes(file_bytes)
    if len(raw) > _MAX_DOCUMENT_BYTES:
        raise Rejected("document_payload_too_large")
    if not platform_supports_document(service, message):
        raise Rejected("document_delivery_forbidden")

    if message.platform == "onebot":
        sender = service_sender(service)
        if not has_attr(sender, "send_document"):
            raise Rejected("document_delivery_forbidden")
        kwargs: dict[str, Any] = {
            "filename": filename,
            "before_send": before_send,
        }
        if supports_kwarg(sender.send_document, "mime_type"):
            kwargs["mime_type"] = mime_type
        if supports_kwarg(sender.send_document, "proactive"):
            kwargs["proactive"] = proactive
        return await sender.send_document(message, raw, **kwargs)

    module = chat_module(service.s, message.platform)
    if (
        module is None
        or not opt_attr(module, "supports_document", False)
        or not callable(opt_attr(module, "send_document"))
    ):
        raise Rejected("document_delivery_forbidden")

    async def still_valid() -> bool:
        return (
            (before_send is None or await before_send())
            and authorize(message, service.s)
            and (proactive or time.time() <= message.reply_deadline(service.s.event_ttl_seconds))
        )

    if not await still_valid():
        raise Rejected("reply_invalidated")
    send_kwargs: dict[str, Any] = {
        "filename": filename,
        "mime_type": mime_type,
        "before_send": still_valid,
    }
    if caption is not None and supports_kwarg(module.send_document, "caption"):
        send_kwargs["caption"] = caption
    if (
        isinstance(reply_to, str)
        and reply_to.strip()
        and opt_attr(module, "supports_reply_anchor", False)
        and supports_kwarg(module.send_document, "reply_to")
    ):
        send_kwargs["reply_to"] = reply_to.strip()
    ident = await module.send_document(message, raw, **send_kwargs)
    return {"message_id": confirmed_message_id(ident)}


async def send_platform_card(
    service: RuntimeServices | Any,
    message: Message,
    text: str,
    *,
    before_send=None,
    reply_to: str | None = None,
) -> dict:
    if message.platform == "onebot":
        sender = service_sender(service)
        if not has_attr(sender, "send_card"):
            raise Rejected("card_delivery_forbidden")
        return await sender.send_card(message, text, before_send=before_send)
    if message.kind != "group":
        raise Rejected("card_group_only")
    if not platform_supports_rich_card(service, message):
        raise Rejected("card_delivery_forbidden")
    rendered_text = safe_output(text, service_secrets(service, configured_secrets), limit=8000)
    if (before_send is not None and not await before_send()) or not authorize(message, service.s):
        raise Rejected("reply_invalidated")
    image_b64 = await render_card_async(rendered_text)
    if before_send is not None and not await before_send():
        raise Rejected("reply_invalidated")
    return await send_platform_meme(
        service, message, image_b64, before_send=before_send, as_sticker=False, reply_to=reply_to
    )


def _anchor_reply_to(module: Any, anchor: dict | None, *, include_anchor: bool) -> str | None:
    if not include_anchor or not isinstance(anchor, dict):
        return None
    if not opt_attr(module, "supports_reply_anchor", False):
        return None
    raw = anchor.get("reply_id")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


async def send_module_chat(
    module: Any,
    message: Message,
    text: str,
    *,
    reply_to: str | None = None,
    before_send=None,
) -> dict:
    send_kwargs: dict[str, Any] = {"before_send": before_send}
    if (
        isinstance(reply_to, str)
        and reply_to.strip()
        and opt_attr(module, "supports_reply_anchor", False)
        and supports_kwarg(module.send_chat, "reply_to")
    ):
        send_kwargs["reply_to"] = reply_to.strip()
    ident = await module.send_chat(message, text, **send_kwargs)
    return {"message_id": confirmed_message_id(ident)}


async def _send_text_bubble(
    service: RuntimeServices | Any,
    message: Message,
    text: str,
    *,
    anchor: dict,
    include_anchor: bool,
    targets,
    before_send,
    apply_output: bool = True,
) -> dict:
    sender = service_sender(service)
    if message.platform == "onebot" and has_attr(sender, "send_action_bubble"):
        return await sender.send_action_bubble(
            message,
            bubble_segments(text, anchor, include_anchor=include_anchor),
            targets=targets,
            before_send=before_send,
        )
    rendered = format_service_output(service, text, apply_output=apply_output)
    if message.platform not in {"onebot", "qq"}:
        module = chat_module(service.s, message.platform)
        if module is not None:
            reply_to = _anchor_reply_to(module, anchor, include_anchor=include_anchor)
            return await send_module_chat(
                module, message, rendered, reply_to=reply_to, before_send=before_send
            )
    return await sender.send(message, rendered, before_send=before_send)


def _pacing_delay(service: RuntimeServices | Any, seconds: float) -> float:
    return 0.0 if float(opt_attr(service.s, "send_delay_max", 0.0) or 0.0) <= 0.0 else seconds


def _text_pacing_seconds(text: str) -> float:
    return min(2.2, 0.8 + len(text) * 0.025 + random.uniform(0, 0.2))


async def _pace_with_typing(service: RuntimeServices | Any, message: Message, seconds: float):
    await send_platform_typing(service, message)
    await asyncio.sleep(_pacing_delay(service, seconds))


# ---------------------------------------------------------------------------
# Unified delivery context & voice/song/bubble primitives
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _DeliveryContext:
    """Shared state and gates for a single multi-bubble outbound delivery."""

    service: RuntimeServices | Any
    message: Message
    anchor: dict[str, Any]
    confirmed: list[dict[str, Any]]
    targets: Callable[[], Awaitable[set[str]]]
    valid: Callable[[], Awaitable[bool]]
    acknowledge: Callable[[str, dict[str, Any]], Awaitable[None]]
    before_send: Callable[[], Awaitable[bool]]
    proactive: bool = False
    explicit_voice: bool = False
    apply_output: bool = True

    @property
    def reply_to_if_first(self) -> str | None:
        return self.anchor.get("reply_id") if not self.confirmed else None


async def _dispatch_platform_audio(
    service: RuntimeServices | Any,
    message: Message,
    audio_bytes: bytes,
    *,
    fmt: str,
    mime_type: str,
    duration_ms: int,
    anchor: dict,
    include_anchor: bool,
    voice_gate: Callable[[], Awaitable[bool]],
    proactive: bool,
    title: str | None = None,
) -> dict | None:
    """Dispatch audio via OneBot or external chat module; return None when fallback is safe."""
    sender = service_sender(service)
    try:
        if message.platform == "onebot" and has_attr(sender, "send_voice"):
            return await sender.send_voice(
                message,
                audio_bytes,
                fmt=fmt,
                duration_ms=duration_ms,
                proactive=proactive,
                before_send=voice_gate,
            )
        module = chat_module(service.s, message.platform)
        if module is None or not opt_attr(module, "supports_voice", False):
            return None
        voice_kwargs: dict[str, Any] = {
            "fmt": fmt,
            "mime_type": mime_type,
            "duration_ms": duration_ms,
            "before_send": voice_gate,
        }
        if title is not None and supports_kwarg(module.send_voice, "title"):
            voice_kwargs["title"] = title
        reply_to = _anchor_reply_to(module, anchor, include_anchor=include_anchor)
        if reply_to is not None and supports_kwarg(module.send_voice, "reply_to"):
            voice_kwargs["reply_to"] = reply_to
        ident = await module.send_voice(message, audio_bytes, **voice_kwargs)
        return {"message_id": confirmed_message_id(ident)}
    except Rejected as exc:
        if str(exc) in _VOICE_PRE_DISPATCH_FALLBACK:
            return None
        raise


async def _deliver_audio_or_fallback(
    service: RuntimeServices | Any,
    message: Message,
    *,
    is_song: bool,
    delay_before: bool,
    delay_seconds: float,
    anchor: dict,
    include_anchor: bool,
    targets,
    valid: Callable[[], Awaitable[bool]],
    acknowledge: Callable[[str, dict], Awaitable[None]],
    before_dispatch: Callable[[], Awaitable[bool]] | None,
    proactive: bool,
    explicit_voice: bool,
    apply_output: bool,
    load_audio: Callable[
        [Any, str], Awaitable[tuple[bytes, str, str, int, str, str | None] | None]
    ],
    fallback_text: str,
    skip_fallback: bool = False,
) -> None:
    if delay_before:
        await _pace_with_typing(service, message, delay_seconds)

    voice_client = service_voice_reply(service)
    supported, preferred_fmt = _resolve_platform_voice_capability(service, message)
    if is_song and message.platform == "telegram":
        preferred_fmt = "mp3"
    scope = service.store.session_scope(message)
    allowed = bool(
        voice_client is not None
        and supported
        and (
            voice_client.allowed_for_song(message)
            if is_song
            else voice_client.allowed_for_message(message)
        )
        and voice_client.can_send_now(
            scope, explicit=explicit_voice, is_group=(message.kind == "group")
        )[0]
    )
    if allowed:
        assert voice_client is not None
        loaded = await load_audio(voice_client, preferred_fmt)
        if loaded is not None:
            audio_bytes, fmt, mime_type, duration_ms, ack_label, title = loaded
            if not await valid():
                raise Rejected("reply_invalidated")
            voice_gate = before_dispatch if before_dispatch is not None else valid
            experience = opt_attr(service_world_state(service), "experience")
            track = opt_attr(experience, "audio_delivery")
            with track(is_song=is_song) if track else nullcontext():
                receipt = await _dispatch_platform_audio(
                    service,
                    message,
                    audio_bytes,
                    fmt=fmt,
                    mime_type=mime_type,
                    duration_ms=duration_ms,
                    anchor=anchor,
                    include_anchor=include_anchor,
                    voice_gate=voice_gate,
                    proactive=proactive,
                    title=title,
                )
            if receipt is not None:
                await acknowledge(ack_label, receipt)
                voice_client.note_sent(scope)
                return

    if skip_fallback:
        return
    if not await valid():
        raise Rejected("reply_invalidated")
    text_gate = before_dispatch if before_dispatch is not None else valid
    receipt = await _send_text_bubble(
        service,
        message,
        fallback_text,
        anchor=anchor,
        include_anchor=include_anchor,
        targets=targets,
        before_send=text_gate,
        apply_output=apply_output,
    )
    await acknowledge(fallback_text, receipt)


async def _deliver_voice_or_fallback(
    service: RuntimeServices | Any,
    message: Message,
    voice_text: str,
    *,
    anchor: dict,
    include_anchor: bool,
    targets,
    valid: Callable[[], Awaitable[bool]],
    acknowledge: Callable[[str, dict], Awaitable[None]],
    before_dispatch: Callable[[], Awaitable[bool]] | None = None,
    proactive: bool = False,
    explicit_voice: bool = False,
    delay_before: bool = False,
    apply_output: bool = True,
) -> None:
    async def load_voice(voice_client: Any, preferred_fmt: str):
        try:
            synth = await voice_client.synthesize(voice_text, output_format=preferred_fmt)
        except Rejected:
            return None
        return (
            synth.audio_bytes,
            synth.fmt,
            synth.mime_type,
            synth.duration_ms,
            f"[语音] {voice_text}",
            None,
        )

    await _deliver_audio_or_fallback(
        service,
        message,
        is_song=False,
        delay_before=delay_before,
        delay_seconds=_text_pacing_seconds(voice_text),
        anchor=anchor,
        include_anchor=include_anchor,
        targets=targets,
        valid=valid,
        acknowledge=acknowledge,
        before_dispatch=before_dispatch,
        proactive=proactive,
        explicit_voice=explicit_voice,
        apply_output=apply_output,
        load_audio=load_voice,
        fallback_text=voice_text,
    )


async def _deliver_song(
    service: RuntimeServices | Any,
    message: Message,
    song_title: str,
    *,
    sing_segment: str | None = None,
    anchor: dict,
    include_anchor: bool,
    targets,
    valid: Callable[[], Awaitable[bool]],
    acknowledge: Callable[[str, dict], Awaitable[None]],
    before_dispatch: Callable[[], Awaitable[bool]] | None = None,
    proactive: bool = False,
    explicit_voice: bool = False,
    delay_before: bool = False,
    has_confirmed_before: bool = False,
    apply_output: bool = True,
) -> None:
    song_lib = service_songs(service)
    allow_full = platform_supports_full_song(message)

    async def load_song(_voice_client: Any, preferred_fmt: str):
        if song_lib is None:
            return None
        load_fn = song_lib.load_for_delivery
        load_kwargs: dict[str, Any] = {"preferred_fmt": preferred_fmt}
        if supports_kwarg(load_fn, "segment"):
            load_kwargs["segment"] = sing_segment
        if supports_kwarg(load_fn, "allow_full"):
            load_kwargs["allow_full"] = allow_full
        try:
            audio_bytes, fmt, mime_type, duration_ms, display_title = await load_fn(
                song_title, **load_kwargs
            )
        except Rejected as exc:
            if str(exc) in _SONG_FALLBACK_ERRORS:
                return None
            raise
        return (
            audio_bytes,
            fmt,
            mime_type,
            duration_ms,
            f"[唱歌：《{display_title}》]",
            display_title,
        )

    await _deliver_audio_or_fallback(
        service,
        message,
        is_song=True,
        delay_before=delay_before,
        delay_seconds=1.0,
        anchor=anchor,
        include_anchor=include_anchor,
        targets=targets,
        valid=valid,
        acknowledge=acknowledge,
        before_dispatch=before_dispatch,
        proactive=proactive,
        explicit_voice=explicit_voice,
        apply_output=apply_output,
        load_audio=load_song,
        fallback_text=f"刚想给你唱《{song_title}》，结果翻半天没找到伴奏…",
        skip_fallback=has_confirmed_before,
    )


# ---------------------------------------------------------------------------
# Shared error classification, affection mute bypass & receipt persistence
# ---------------------------------------------------------------------------


def safe_delivery_detail(exc: Rejected) -> str:
    code = str(exc).strip()
    return code if re.fullmatch(r"[a-z0-9_]{1,64}", code) else "delivery_uncertain"


def classify_delivery_rejection(exc: Rejected, *, has_confirmed: bool) -> tuple[str, str, bool]:
    """Map a ``Rejected`` delivery failure to ``(status, detail, record_uncertain)``."""
    code = str(exc).strip()
    if code in {"reply_invalidated", "plugin_dispatch_revoked"}:
        return ("cancelled", "reply_invalidated", False)
    if code in PRE_DISPATCH_REJECTED and not has_confirmed:
        return ("failed", code, False)
    return ("uncertain", safe_delivery_detail(exc), True)


def extract_farewell_bypass_ids(actions: dict[str, Any], message: Message) -> set[str]:
    raw_ids = {
        str(u).strip()
        for u in (actions.get("farewell_bypass_user_ids") or [])
        if isinstance(u, str) and str(u).strip()
    }
    if actions.get("farewell_bypass_mute"):
        raw_ids.add(message.user_id)
    return raw_ids


async def is_affection_muted_only(service: RuntimeServices | Any, message: Message) -> bool:
    """Return True only if the message sender is muted due to zero affection (never manual mute)."""
    if message.platform == "onebot":
        return await service.moderation.is_affection_muted(message.user_id)
    identity = service_identity(service)
    if identity is None or not identity.is_muted(message.platform, message.user_id):
        return False
    pid = identity.cached_person_id(message.platform, message.user_id)
    if pid is None:
        pid = await identity.resolve_person_id(message.platform, message.user_id, create=False)
    if pid is None:
        return False
    return (await identity.person_mute_source(pid)) == "ai_affection_zero"


async def verify_farewell_bypass_users(
    service: RuntimeServices | Any,
    candidates: list[Message],
    raw_bypass_ids: set[str],
) -> tuple[set[tuple[str, str]], set[str]]:
    """Re-verify farewell mute bypass targets so manually muted users never slip through."""
    verified_pairs: set[tuple[str, str]] = set()
    verified_uids: set[str] = set()
    if not raw_bypass_ids:
        return verified_pairs, verified_uids
    for candidate in candidates:
        pair = (candidate.platform, candidate.user_id)
        if (
            candidate.user_id in raw_bypass_ids
            and pair not in verified_pairs
            and await is_affection_muted_only(service, candidate)
        ):
            verified_pairs.add(pair)
            verified_uids.add(candidate.user_id)
    return verified_pairs, verified_uids


async def persist_ack(
    service: RuntimeServices | Any, reply, position, text, receipt, epoch, digest=None
):
    if not valid_receipt(receipt, platform=reply["message"]["platform"]):
        raise Rejected("onebot_send_unconfirmed")
    data = {
        "message": reply["message"],
        "epoch": epoch,
        "text": text,
        "message_id": str(receipt["message_id"]),
        "digest": digest,
        "participants": reply.get("participants") or [reply["message"]],
        "consumed_image_events": reply.get("consumed_image_events") or [],
        "consumed_file_events": reply.get("consumed_file_events") or [],
    }
    world = service_world_state(service)
    async with service.store.transaction():
        now = world.clock() if world and world.experience.ready else time.time()
        await service.store.db.execute(
            "INSERT OR IGNORE INTO outbox_bubble_receipts VALUES (?,?,?,?,0)",
            (
                reply["id"],
                position,
                service.store.vault.seal(f"ack:{reply['id']}:{position}", data),
                now,
            ),
        )
        if world and world.experience.ready:
            await world.experience.spend_chat_tx(reply["id"], now, message=reply["message"])
    return data


async def _apply_confirmed_session_effects(
    service: RuntimeServices | Any,
    reply_id: str,
    message: Message,
    data: list[dict[str, Any]],
    epoch: int,
) -> None:
    remembered_group = False
    combined_text = "\n".join(d["text"] for d in data)
    for item in data:
        receipt = {"message_id": item["message_id"]}

        async def remember_sent(receipt=receipt):
            nonlocal remembered_group
            if await service.store.runtime.attention.record_sent(message, receipt):
                if not remembered_group and message.kind == "group":
                    remembered_group = True
                    await service.store.runtime.filters.remember_group(
                        message.model_copy(
                            update={
                                "event_id": "sent:" + str(reply_id),
                                "user_id": message.bot_id,
                                "images": [],
                                "text": "[哈基米已回复] " + service.output(combined_text),
                                "created_at": time.time(),
                            }
                        )
                    )

        await service.sessions.receive_outgoing(
            message,
            item["message_id"],
            item["text"],
            expected_epoch=epoch,
            on_confirmed=remember_sent,
        )
    service.store.runtime.filters.spoke(message)
    if message.kind == "group":
        members = [
            Message.model_validate(m) for m in data[0].get("participants", [data[0]["message"]])
        ]
        await service.public_memory.record(
            reply_id, message, members, combined_text, expected_epoch=epoch
        )
        if consumed := data[0].get("consumed_image_events") or []:
            await service.store.groups.mark_images_consumed(message, consumed)
        if consumed_files := data[0].get("consumed_file_events") or []:
            await service.store.groups.mark_files_consumed(message, consumed_files)
    if service.diary and combined_text.strip():
        await service.diary.bot_reply(reply_id, message, combined_text)


async def _commit_receipts_and_world_tx(
    service: RuntimeServices | Any,
    reply_id: str,
    message: Message,
    data: list[dict[str, Any]],
    rows: list[Any],
    confirmed_at: float,
) -> tuple[Any, list[dict[str, str]]]:
    newly_shared_public: list[dict[str, str]] = []
    world = service_world_state(service)
    async with service.store.transaction():
        if world and world.experience.ready:
            dedicated = None
            if reply_id.startswith("jit:"):
                ticket = await service.store.one(
                    "SELECT n.event_id FROM scheduled_intents t JOIN world_news n "
                    "ON n.intent_id=t.id WHERE t.id=? "
                    "AND (action_name='qq.speak' OR action_name LIKE '%.speak') "
                    "AND expected_bubbles>0 AND expected_bubbles="
                    "(SELECT COUNT(*) FROM outbox_bubble_receipts WHERE reply_id=?)",
                    (reply_id[4:], reply_id),
                )
                dedicated = ticket[0] if ticket else None
            shared = await world.experience.confirmed_tx(
                message,
                reply_id,
                confirmed_at,
                [item["text"] for item in data],
                dedicated=dedicated,
            )
            if isinstance(shared, list):
                newly_shared_public = shared
        await service.store.db.executemany(
            "UPDATE outbox_bubble_receipts SET applied=1 WHERE reply_id=? AND position=?",
            [(reply_id, row["position"]) for row in rows],
        )
    return world, newly_shared_public


async def _dismiss_shared_group_resonance(
    service: RuntimeServices | Any,
    newly_shared_public: list[dict[str, str]],
    confirmed_at: float,
) -> None:
    dismiss_fn = opt_attr(service_resonance(service), "dismiss_group_shares_for_event")
    if not callable(dismiss_fn):
        return
    for news_item in newly_shared_public:
        if not isinstance(news_item, dict):
            continue
        try:
            dismiss_kwargs: dict[str, Any] = {
                "source_event_id": str(news_item.get("event_id") or ""),
                "source": str(news_item.get("source") or ""),
                "ref": str(news_item.get("ref") or ""),
                "title": str(news_item.get("title") or ""),
            }
            if supports_kwarg(dismiss_fn, "now"):
                dismiss_kwargs["now"] = confirmed_at
            await dismiss_fn(**dismiss_kwargs)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


async def apply_receipts(service: RuntimeServices | Any, reply_id: str):
    async with service.store.lock:
        rows = await service.store.all(
            "SELECT * FROM outbox_bubble_receipts WHERE reply_id=? AND applied=0 ORDER BY position",
            (reply_id,),
        )
    if not rows:
        return []
    data = [service.store.vault.open(f"ack:{reply_id}:{r['position']}", r["payload"]) for r in rows]
    message = Message.model_validate(data[0]["message"])
    epoch = data[0]["epoch"]
    appended = await service.sessions.reply_batch(message, reply_id, data, expected_epoch=epoch)
    if appended:
        await _apply_confirmed_session_effects(service, reply_id, message, data, epoch)
    # Idempotent B receipts/public index make crashes before this marker safe to recover.
    confirmed_at = min(r["created"] for r in rows)
    world, newly_shared_public = await _commit_receipts_and_world_tx(
        service, reply_id, message, data, rows, confirmed_at
    )
    if world and world.experience.ready:
        await world.refresh()
    if newly_shared_public:
        await _dismiss_shared_group_resonance(service, newly_shared_public, confirmed_at)
    return data if appended else []


async def recover_receipts(service: RuntimeServices | Any):
    async with service.store.lock:
        rows = await service.store.all(
            "SELECT DISTINCT reply_id FROM outbox_bubble_receipts WHERE applied=0"
        )
    for row in rows:
        await apply_receipts(service, row[0])


# ---------------------------------------------------------------------------
# Unified multi-bubble / audio / reaction delivery loop helpers
# ---------------------------------------------------------------------------


async def _deliver_text_bubbles(ctx: _DeliveryContext, bubbles: list[str]) -> None:
    for text in bubbles:
        if ctx.confirmed:
            await _pace_with_typing(ctx.service, ctx.message, _text_pacing_seconds(text))
        if not await ctx.valid():
            raise Rejected("reply_invalidated")
        receipt = await _send_text_bubble(
            ctx.service,
            ctx.message,
            text,
            anchor=ctx.anchor,
            include_anchor=not ctx.confirmed,
            targets=ctx.targets,
            before_send=ctx.before_send,
            apply_output=ctx.apply_output,
        )
        await ctx.acknowledge(text, receipt)


async def _deliver_audio_attachment(
    ctx: _DeliveryContext,
    *,
    sing_song: str | None,
    sing_segment: str | None = None,
    voice_text: str | None,
) -> None:
    had_confirmed = bool(ctx.confirmed)
    shared = dict(
        anchor=ctx.anchor,
        include_anchor=not had_confirmed,
        targets=ctx.targets,
        valid=ctx.valid,
        acknowledge=ctx.acknowledge,
        before_dispatch=ctx.before_send,
        proactive=ctx.proactive,
        explicit_voice=ctx.explicit_voice,
        delay_before=had_confirmed,
        apply_output=ctx.apply_output,
    )
    if sing_song:
        await _deliver_song(
            ctx.service,
            ctx.message,
            sing_song,
            sing_segment=sing_segment,
            has_confirmed_before=had_confirmed,
            **shared,
        )
    elif voice_text:
        await _deliver_voice_or_fallback(ctx.service, ctx.message, voice_text, **shared)


async def _deliver_reactions_and_poke(
    service: RuntimeServices | Any,
    message: Message,
    *,
    emoji_like: str | None,
    reaction_target_id: str | None,
    poke_qq: str | None,
    poke_pool: Callable[[], Awaitable[set[str]]],
    before_send: Callable[[], Awaitable[bool]],
) -> bool:
    did_any = False
    if emoji_like and reaction_target_id and platform_supports_emoji_like(service, message):
        try:
            if await send_platform_emoji_like(
                service, message, reaction_target_id, emoji_like, before_send=before_send
            ):
                did_any = True
        except asyncio.CancelledError:
            raise
        except Rejected as exc:
            if not did_any and str(exc) in {
                "plugin_not_dispatched",
                "plugin_dispatch_revoked",
                "reply_invalidated",
            }:
                raise
        except Exception:
            pass
    if poke_qq and platform_supports(service, message, "poke"):
        try:
            if poke_qq in await poke_pool() and await service.sender.send_poke(
                message, poke_qq, before_send=before_send
            ):
                did_any = True
        except asyncio.CancelledError:
            raise
        except Rejected as exc:
            if not did_any and str(exc) in {
                "plugin_not_dispatched",
                "plugin_dispatch_revoked",
                "reply_invalidated",
            }:
                raise
        except Exception:
            pass
    return did_any


# ---------------------------------------------------------------------------
# Action reply delivery (outbox)
# ---------------------------------------------------------------------------


class ReplyDispatch:
    """Recheck volatile outbox grants at the socket after durable validation."""

    def __init__(self, service, reply, message, members):
        self.service, self.reply, self.message, self.members = service, reply, message, members
        self.turn = service.hot.track_turn(message, members)
        self.bypass_ids = extract_farewell_bypass_ids(reply.get("actions") or {}, message)
        self.verified_uids: set[str] = set()
        self.rejection_reason: str = ""

    async def verify_bypass(self):
        pairs, self.verified_uids = await verify_farewell_bypass_users(
            self.service, [self.message, *self.members], self.bypass_ids
        )
        return pairs

    def __call__(self) -> bool:
        service, reply, message = self.service, self.reply, self.message
        try:
            service.store.queue.check_reply_transport(reply, message.platform)
        except Rejected as exc:
            self.rejection_reason = str(exc)
            return False
        if not reply.get("proactive") and time.time() > min(
            reply["expires"], message.reply_deadline(service.s.event_ttl_seconds)
        ):
            self.rejection_reason = "reply_invalidated"
            return False
        if self.turn.revoked or not service.batch_authorized(
            message, self.members, bypass_mute_user_ids=self.verified_uids
        ):
            self.rejection_reason = "reply_invalidated"
            return False
        self.rejection_reason = ""
        return True


def _build_action_validator(
    service: RuntimeServices | Any,
    reply: dict[str, Any],
    message: Message,
    members: list[Message],
    epoch: int,
    dispatch: ReplyDispatch,
) -> Callable[[], Awaitable[bool]]:
    store = service.store
    reply_id = reply["id"]
    identity = service_identity(service)

    async def valid() -> bool:
        if await service.recalled(members) or time.time() > message.reply_deadline(
            service.s.event_ttl_seconds
        ):
            return False
        if any(
            service.hot.recalled(m)
            or any(service.hot.recalled(m, ref) for ref in m.quoted_event_ids)
            for m in members
        ):
            return False
        verified_pairs = await dispatch.verify_bypass()
        if identity is not None and any(
            identity.is_muted(m.platform, m.user_id)
            and (m.platform, m.user_id) not in verified_pairs
            for m in members
        ):
            return False
        if not await service.bot_guard.may_process(message, reply_id):
            return False
        async with store.lock:
            row = await store.one("SELECT status,expires FROM outbox WHERE id=?", (reply_id,))
        if not row or row["status"] != "sending" or time.time() > row["expires"]:
            return False
        if await session_epoch(service.sessions, message) != epoch:
            return False
        return dispatch()

    return valid


def _resolve_delivery_anchor(
    service: RuntimeServices | Any,
    message: Message,
    members: list[Message],
    actions: dict[str, Any],
) -> dict[str, Any]:
    anchor = dict(actions.get("anchor", {}))
    if message.kind != "group" or (
        service.bot_guard.known_bot(message) and not service.bot_guard.is_owner_invited(message)
    ):
        return {}
    drift = service.hot.intervening(
        message, actions.get("watermark", 0), {m.user_id for m in members}
    )
    if drift == 0:
        anchor["reply_id"] = None
    elif drift >= 3:
        anchor["reply_id"] = next(
            (
                m.event_id
                for m in reversed(members)
                if m.event_id.lstrip("-").isdigit()
                and (not service.bot_guard.known_bot(m) or service.bot_guard.is_owner_invited(m))
            ),
            None,
        )
    return anchor


async def _reserve_delivery_sticker(
    service: RuntimeServices | Any,
    message: Message,
    members: list[Message],
    reply: dict[str, Any],
    actions: dict[str, Any],
    *,
    has_reply_body: bool,
) -> dict[str, Any] | None:
    if not platform_supports_sticker(service, message):
        return None
    label = actions.get("sticker", {}).get("label")
    is_public = bool(actions.get("public", message.kind == "group"))
    force_sticker = (not has_reply_body and bool(label)) or explicit_meme_request(
        *(m.text for m in members), message.text
    )
    scope = service.store.session_scope(message)
    if reply.get("_meme_reserved") or await service.memes.reserve_reply(
        scope, reply["id"], label, public=is_public, force=force_sticker
    ):
        # A retry owns the original rate-limit slot, never cached image bytes.
        reply["_meme_reserved"] = True
        return await service.memes.choose(label, scope)
    return None


async def _send_reserved_sticker(
    ctx: _DeliveryContext,
    actions: dict[str, Any],
    sticker_choice: dict[str, Any] | None,
) -> None:
    if not sticker_choice:
        return

    async def image_valid() -> bool:
        return await ctx.service.memes.choice_valid(sticker_choice) and await ctx.valid()

    if not await image_valid():
        raise Rejected("reply_invalidated")
    receipt = await send_platform_meme(
        ctx.service,
        ctx.message,
        sticker_choice["data"],
        before_send=image_valid,
        as_sticker=True,
        reply_to=ctx.reply_to_if_first,
    )
    await ctx.acknowledge("[本地表情：" + actions["sticker"]["label"] + "]", receipt)
    await ctx.service.memes.confirm_choice(
        ctx.service.store.session_scope(ctx.message), sticker_choice["digest"]
    )


async def _deliver_doodle(
    ctx: _DeliveryContext,
    doodle_spec: str,
    *,
    has_confirmed_before: bool = False,
) -> None:
    if not doodle_spec:
        return
    if ctx.confirmed:
        await _pace_with_typing(ctx.service, ctx.message, 0.5)
    if not await ctx.valid():
        raise Rejected("reply_invalidated")

    fallback_reason: str | None = None
    if not platform_supports_image(ctx.service, ctx.message):
        fallback_reason = "image_delivery_forbidden"
    else:
        try:
            image_bytes, mime_type, filename = await render_doodle_async(
                doodle_spec,
                plugin_bus=opt_attr(ctx.service, "plugin_bus"),
                settings=ctx.service.s,
            )
            if not await ctx.valid():
                raise Rejected("reply_invalidated")
            receipt = await send_platform_image(
                ctx.service,
                ctx.message,
                image_bytes,
                mime_type=mime_type,
                filename=filename,
                reply_to=ctx.reply_to_if_first,
                before_send=ctx.valid,
                proactive=ctx.proactive,
            )
            await ctx.acknowledge("[随手涂鸦]", receipt)
            try:
                await record_doodle_attempt(ctx.service.store, ctx.message)
            except Exception:
                pass
            return
        except Rejected as exc:
            code = str(exc).strip()
            if code in _DOODLE_FALLBACK_ERRORS:
                fallback_reason = code
            else:
                raise

    if has_confirmed_before or ctx.confirmed:
        return
    if not await ctx.valid():
        raise Rejected("reply_invalidated")
    fallback_text = (
        "刚想给你画张随手涂鸦，结果画板暂时掉线了喵…"
        if fallback_reason == "doc_render_remote_unavailable"
        else "刚想给你画张随手涂鸦，结果笔滑没画出来喵…"
    )
    receipt = await _send_text_bubble(
        ctx.service,
        ctx.message,
        fallback_text,
        anchor=ctx.anchor,
        include_anchor=not ctx.confirmed,
        targets=ctx.targets,
        before_send=ctx.before_send,
        apply_output=ctx.apply_output,
    )
    await ctx.acknowledge(fallback_text, receipt)


async def _deliver_action_body(
    ctx: _DeliveryContext,
    reply: dict[str, Any],
    members: list[Message],
    actions: dict[str, Any],
) -> None:
    raw_bubbles = [b for b in actions.get("bubbles", [])[:3] if b.strip()]
    voice_text = str(actions.get("voice_text") or "").strip()
    sing_song = str(actions.get("sing_song") or "").strip()
    raw_sing_segment = actions.get("sing_segment")
    sing_segment = (
        str(raw_sing_segment).strip()
        if isinstance(raw_sing_segment, str) and raw_sing_segment.strip()
        else None
    )
    raw_doodle_spec = actions.get("doodle_spec")
    doodle_spec = (
        str(raw_doodle_spec).strip()
        if isinstance(raw_doodle_spec, str) and raw_doodle_spec.strip()
        else ""
    )
    has_reply_body = bool(raw_bubbles or voice_text or sing_song or doodle_spec)
    sticker_choice = await _reserve_delivery_sticker(
        ctx.service, ctx.message, members, reply, actions, has_reply_body=has_reply_body
    )
    ctx.anchor = _resolve_delivery_anchor(ctx.service, ctx.message, members, actions)

    if actions["sticker"].get("timing") == "before_text":
        await _send_reserved_sticker(ctx, actions, sticker_choice)
        if sticker_choice and has_reply_body:
            await asyncio.sleep(_pacing_delay(ctx.service, 0.6))

    folded = actions.get("folded") if ctx.message.kind == "group" else None
    card_source = folded or "\n".join(raw_bubbles)
    if (
        actions.get("allow_text_card", True)
        and ctx.message.kind == "group"
        and platform_supports_rich_card(ctx.service, ctx.message)
        and card_source
        and should_render_rich_card(card_source, ctx.service.s.text_card_mode)
    ):
        receipt = await send_platform_card(
            ctx.service,
            ctx.message,
            card_source,
            before_send=ctx.valid,
            reply_to=ctx.reply_to_if_first,
        )
        await ctx.acknowledge(card_source, receipt)
    elif folded and ctx.message.platform == "onebot":
        receipt = await ctx.service.sender.send_folded(ctx.message, folded, before_send=ctx.valid)
        await ctx.acknowledge(folded, receipt)
    else:
        text_bubbles = raw_bubbles or (
            [str(folded).strip()] if folded and str(folded).strip() else []
        )
        await _deliver_text_bubbles(ctx, text_bubbles)

    await _deliver_audio_attachment(
        ctx, sing_song=sing_song, sing_segment=sing_segment, voice_text=voice_text
    )

    if doodle_spec:
        await _deliver_doodle(ctx, doodle_spec, has_confirmed_before=bool(ctx.confirmed))

    if actions["sticker"].get("timing") != "before_text" and sticker_choice:
        if ctx.confirmed:
            await asyncio.sleep(_pacing_delay(ctx.service, 0.6))
        await _send_reserved_sticker(ctx, actions, sticker_choice)


async def _finalize_action_delivery(
    service: RuntimeServices | Any,
    reply_id: str,
    message: Message,
    actions: dict[str, Any],
    *,
    status: str,
) -> None:
    applied = await asyncio.shield(apply_receipts(service, reply_id))
    commit = actions.get("chain_commit")
    if applied:
        service.store.runtime.filters.spoke(message)
        service.compressor.schedule(message)
        await service.bot_guard.extend_cooldown(message, reply_id)
        if commit and status == "sent":
            await asyncio.shield(
                service.sessions.commit_chain(
                    message,
                    lane=commit["lane"],
                    interaction_id=commit["interaction_id"],
                    expected_epoch=commit["epoch"],
                    trim_version=commit["trim_version"],
                    system_digest=commit["system_digest"],
                    covered_seq=commit["covered_seq"],
                    source_ids=commit.get("source_ids"),
                    reply_id=reply_id,
                    turns=commit.get("turns", 1),
                    context_digests=commit.get("context_digests"),
                    seen_nearby=commit.get("seen_nearby"),
                    chain_tokens=commit.get("chain_tokens", 0),
                    chain_media_tokens=commit.get("chain_media_tokens", 0),
                )
            )
            return
    if commit:
        await asyncio.shield(service.sessions.invalidate_chains(message))


async def deliver_actions(service: RuntimeServices | Any, reply: dict[str, Any]) -> bool:
    store = service.store
    message = Message.model_validate(reply["message"])
    members = [Message.model_validate(m) for m in reply.get("participants", [])] or [message]
    actions = reply["actions"]
    epoch = reply.get("session_epoch", -1)
    farewell_bypass_mute = bool(actions.get("farewell_bypass_mute")) and (
        await is_affection_muted_only(service, message)
    )
    dispatch = ReplyDispatch(service, reply, message, members)
    status, detail, confirmed, position = "sent", "", [], 0
    valid = _build_action_validator(service, reply, message, members, epoch, dispatch)

    async def targets() -> set[str]:
        allowed = set(reply.get("allowed_at_qqs", [])) - {
            service.s.onebot_self_id,
            "all",
            "0",
            *service.s.muted_user_ids,
        }
        for bot in allowed & service.s.bot_qq_ids:
            if not await service.bot_guard.allowed_reply_target(message, bot):
                allowed.discard(bot)
        return allowed

    async def poke_pool() -> set[str]:
        if message.kind == "private":
            return {message.user_id} - {service.s.onebot_self_id, *service.s.muted_user_ids}
        return await targets()

    async def acknowledge(text: str, receipt: dict) -> None:
        nonlocal position
        data = await persist_ack(
            service, reply, position, text, receipt, epoch, actions.get("image_digest")
        )
        confirmed.append(data)
        position += 1

    ctx = _DeliveryContext(
        service=service,
        message=message,
        anchor=dict(actions.get("anchor", {})),
        confirmed=confirmed,
        targets=targets,
        valid=valid,
        acknowledge=acknowledge,
        before_send=valid,
        proactive=bool(reply.get("proactive")),
        explicit_voice=bool(actions.get("explicit_voice")),
        apply_output=True,
    )
    reaction_target_id = ctx.anchor.get("reply_id") or next(
        (m.event_id for m in reversed(members) if m.event_id.lstrip("-").isdigit()), None
    )

    try:
        with (
            message.outbox_deadline(reply.get("video_deadline")),
            delivery_guard(dispatch),
            farewell_send_bypass(message) if farewell_bypass_mute else nullcontext(),
        ):
            if not await valid():
                raise Rejected(dispatch.rejection_reason or "reply_invalidated")
            await service.bot_guard.extend_cooldown(message, reply["id"], before_send=True)
            if not actions.get("abstain"):
                await _deliver_action_body(ctx, reply, members, actions)
            did_reaction = await _deliver_reactions_and_poke(
                service,
                message,
                emoji_like=actions.get("emoji_like"),
                reaction_target_id=reaction_target_id,
                poke_qq=actions.get("poke_qq"),
                poke_pool=poke_pool,
                before_send=valid,
            )
            if actions.get("abstain"):
                status, detail = (
                    ("sent", "reaction_only") if did_reaction else ("cancelled", "empty_reply")
                )
            elif not confirmed and not did_reaction:
                status, detail = "cancelled", "empty_reply"
    except asyncio.CancelledError:
        # ACKs already journalled; restart applies them once. Unknown sends stay uncertain.
        raise
    except Rejected as exc:
        if (
            str(exc) in {"plugin_dispatch_revoked", "reply_invalidated"}
            and dispatch.rejection_reason
        ):
            exc = Rejected(dispatch.rejection_reason)
        if str(exc) == "plugin_not_dispatched" and not confirmed:
            # No first bubble left the host. Keep the chain and let the next
            # claim recheck the epoch, expiry, recalls and chat permissions.
            if await store.queue.defer_unsubmitted_reply(reply):
                status = "pending"
                return True
            exc = Rejected("reply_invalidated")
        status, detail, uncertain = classify_delivery_rejection(exc, has_confirmed=bool(confirmed))
        if uncertain:
            service.record("delivery_uncertain")
    except Exception:
        status, detail = "uncertain", "delivery_uncertain"
        service.record("delivery_uncertain")
    finally:
        if status != "pending":
            await _finalize_action_delivery(service, reply["id"], message, actions, status=status)

    finished = await store.finish_reply(reply["id"], status)
    await service._finish_delivery_audit(
        reply, status if finished else "cancelled", detail if finished else "session_reset"
    )
    return True


# ---------------------------------------------------------------------------
# Proactive JIT delivery
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ProactiveDeliveryPlan:
    abstain: bool
    bubbles: list[str]
    voice_text: str | None
    sing_song: str | None
    sing_segment: str | None
    emoji_like: str | None
    poke_qq: str | None
    reaction_target_id: str | None
    can_emoji: bool
    can_poke: bool
    anchor_dict: dict[str, Any]

    @property
    def is_empty(self) -> bool:
        return (
            (self.abstain or (not self.bubbles and not self.voice_text and not self.sing_song))
            and not self.can_emoji
            and not self.can_poke
        )

    @property
    def expected_bubbles(self) -> int | None:
        if self.can_emoji or self.can_poke:
            return None
        return len(self.bubbles) + (1 if (self.sing_song or self.voice_text) else 0)


def _parse_proactive_jit_plan(
    service: RuntimeServices | Any,
    message: Message,
    raw_action_or_text: str,
) -> _ProactiveDeliveryPlan:
    is_group = message.kind == "group"
    public_chat = is_group or not is_persona_owner(message, service.s)
    secrets = service_secrets(service, configured_secrets)
    raw = str(raw_action_or_text or "")

    song_lib = service_songs(service)
    voice_client = service_voice_reply(service)
    voice_supported, _ = _resolve_platform_voice_capability(service, message)
    cooldown_ok = bool(
        voice_client is not None
        and voice_supported
        and voice_client.can_send_now(
            service.store.session_scope(message), explicit=False, is_group=is_group
        )[0]
    )
    allow_voice = cooldown_ok and voice_client.allowed_for_message(message)
    allow_song = (
        cooldown_ok
        and song_lib is not None
        and bool(song_lib.titles)
        and voice_client.allowed_for_song(message)
    )

    abstain, emoji_like, poke_qq = False, None, None
    voice_text, sing_song, sing_segment = None, None, None
    anchor_dict: dict[str, Any] = {"reply_id": None, "mentions": []}
    bubbles: list[str] = []

    if raw.lstrip().startswith("{"):
        actions, _ = parse_actions(
            raw,
            public=public_chat,
            allowed_at=(),
            allowed_reply=(),
            labels=opt_attr(service_memes(service), "labels", ()),
            settings=service.s,
            allowed_poke={message.user_id} if message.kind == "private" else (),
            allow_longnick=False,
            allow_sticker=False,
            allow_voice=allow_voice,
            allow_sing_song=allow_song,
            song_titles=song_lib.titles if song_lib is not None else (),
        )
        abstain = bool(actions.abstain)
        emoji_like, poke_qq = actions.emoji_like, actions.poke_qq
        voice_text = actions.voice_text if not abstain else None
        sing_song = actions.sing_song if not abstain else None
        sing_segment = actions.sing_segment if (not abstain and sing_song) else None
        anchor_dict = {"reply_id": None, "mentions": list(actions.anchor.mentions)}
        if not abstain:
            for item in actions.bubbles[:3]:
                if item.strip() and (filtered := filter_reply_links(item, public=is_group).strip()):
                    bubbles.append(safe_output(filtered, secrets, limit=218))
    elif filtered := filter_reply_links(raw, public=is_group).strip():
        bubbles = [safe_output(filtered, secrets, limit=218)]

    reaction_target_id = (
        str(message.event_id) if _NUMERIC_EVENT_ID_RE.fullmatch(str(message.event_id)) else None
    )
    return _ProactiveDeliveryPlan(
        abstain=abstain,
        bubbles=bubbles,
        voice_text=voice_text,
        sing_song=sing_song,
        sing_segment=sing_segment,
        emoji_like=emoji_like,
        poke_qq=poke_qq,
        reaction_target_id=reaction_target_id,
        can_emoji=bool(
            emoji_like and reaction_target_id and platform_supports_emoji_like(service, message)
        ),
        can_poke=bool(
            poke_qq
            and message.kind == "private"
            and poke_qq == message.user_id
            and platform_supports(service, message, "poke")
        ),
        anchor_dict=anchor_dict,
    )


async def _record_proactive_side_effects(service: RuntimeServices | Any, message: Message) -> None:
    note_fn = opt_attr(service.store.runtime.filters, "note_proactive_spoke")
    if callable(note_fn):
        note_fn(message)
    world = service_world_state(service)
    if world is not None:
        now_ts = world_clock(world, time.time)
        if message.kind == "group":
            await world.record_group_proactive(service.store.session_scope(message), now=now_ts)
        await world.update_state(last_proactive_at=now_ts)


async def _reserve_proactive_intent(
    service: RuntimeServices | Any, intent_id: str | None, expected: int | None
) -> bool:
    if intent_id is None:
        return True
    async with service.store.transaction():
        cur = await service.store.db.execute(
            "UPDATE scheduled_intents SET expected_bubbles=? WHERE id=? AND status='executing'",
            (expected, intent_id),
        )
        return cur.rowcount == 1


async def deliver_proactive_jit(
    service: RuntimeServices | Any,
    message: Message,
    raw_action_or_text: str,
    *,
    reply_id: str,
    intent_id: str | None = None,
    still_allowed: Callable[[], bool] = lambda: True,
    before_delivery: Callable[[], Awaitable[bool]] | None = None,
    allow_direct_group_reply: bool = False,
) -> dict:
    """Deliver JIT proactive bubbles sequentially with at-most-once ambiguity safety."""
    plan = _parse_proactive_jit_plan(service, message, raw_action_or_text)
    if plan.is_empty:
        return {"status": "abstained", "bubbles_sent": 0}

    identity = service_identity(service)

    hot = opt_attr(service, "hot")
    turn = hot.track_turn(message, [message]) if hot is not None else None

    def permitted() -> bool:
        hooks = get_platform_hooks(message.platform)
        if not (
            not (turn and turn.revoked)
            and still_allowed()
            and hooks is not None
            and authorize(message, service.s)
            and (identity is None or not identity.is_muted(message.platform, message.user_id))
        ):
            return False
        if allow_direct_group_reply and message.kind == "group":
            policies = getattr(service.s, "group_policies", {}) or {}
            scope_key = f"{message.platform}:{message.conversation_id}"
            return policies.get(scope_key, "at_only") != "muted"
        return bool(hooks.allowed_proactive(message, service.s))

    if not permitted() or not await _reserve_proactive_intent(
        service, intent_id, plan.expected_bubbles
    ):
        return {"status": "cancelled", "bubbles_sent": 0}

    epoch = await session_epoch(service.sessions, message)
    synthetic_reply = {
        "id": reply_id,
        "message": message.model_dump(),
        "participants": [message.model_dump()],
    }
    confirmed: list[dict[str, Any]] = []
    position, dispatched, applied_done = 0, False, False

    async def valid() -> bool:
        return (
            await session_epoch(service.sessions, message) == epoch
            and permitted()
            and (before_delivery is None or await before_delivery())
        )

    async def empty_targets() -> set[str]:
        return set()

    async def poke_pool() -> set[str]:
        return {message.user_id} if plan.can_poke else set()

    async def apply_confirmed() -> None:
        nonlocal applied_done
        if confirmed and not applied_done:
            applied_done = True
            await asyncio.shield(apply_receipts(service, reply_id))
            await asyncio.shield(_record_proactive_side_effects(service, message))

    async def before_bubble_send() -> bool:
        nonlocal dispatched
        if not await valid():
            return False
        dispatched = True
        return True

    async def acknowledge(ack_text: str, ack_receipt: dict) -> None:
        nonlocal position, dispatched
        dispatched = True
        data = await persist_ack(service, synthetic_reply, position, ack_text, ack_receipt, epoch)
        confirmed.append(data)
        position += 1

    ctx = _DeliveryContext(
        service=service,
        message=message,
        anchor=plan.anchor_dict,
        confirmed=confirmed,
        targets=empty_targets,
        valid=valid,
        acknowledge=acknowledge,
        before_send=before_bubble_send,
        proactive=True,
        explicit_voice=False,
        apply_output=False,
    )

    try:
        with delivery_guard(permitted):
            await _deliver_text_bubbles(ctx, plan.bubbles[:3])
            await _deliver_audio_attachment(
                ctx,
                sing_song=plan.sing_song,
                sing_segment=plan.sing_segment,
                voice_text=plan.voice_text,
            )
            did_reaction = await _deliver_reactions_and_poke(
                service,
                message,
                emoji_like=plan.emoji_like if plan.can_emoji else None,
                reaction_target_id=plan.reaction_target_id if plan.can_emoji else None,
                poke_qq=plan.poke_qq if plan.can_poke else None,
                poke_pool=poke_pool,
                before_send=valid,
            )
        if confirmed:
            await apply_confirmed()
            return {
                "status": "sent",
                "bubbles_sent": len(confirmed),
                "reply_id": reply_id,
                "message_ids": [d["message_id"] for d in confirmed],
            }
        if did_reaction:
            await _record_proactive_side_effects(service, message)
            return {
                "status": "sent",
                "bubbles_sent": 0,
                "reaction_only": True,
                "reply_id": reply_id,
            }
        return {"status": "abstained", "bubbles_sent": 0}
    except asyncio.CancelledError:
        if confirmed:
            await apply_confirmed()
        raise
    except Rejected as exc:
        if str(exc) in {"onebot_not_dispatched", "plugin_not_dispatched"} and not confirmed:
            return {"status": "not_dispatched", "bubbles_sent": 0}
        if not confirmed and (
            str(exc) == "plugin_dispatch_revoked"
            or (str(exc) == "reply_invalidated" and not dispatched)
        ):
            return {"status": "cancelled", "bubbles_sent": 0}
        if confirmed:
            await apply_confirmed()
        return {"status": "uncertain", "bubbles_sent": len(confirmed)}
    except Exception:
        if confirmed:
            await apply_confirmed()
        return {"status": "uncertain", "bubbles_sent": len(confirmed)}
