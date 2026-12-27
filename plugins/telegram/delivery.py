"""Outbound delivery, media fetch, and live config update handlers for TelegramPlugin."""

from __future__ import annotations

import base64
import binascii
import contextlib
import logging
import mimetypes
import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from hakimi_plugin_sdk import BlobResult, PluginRpcError

from .helpers import (
    _MAX_CONFIG_IDS,
    _MAX_FETCH_BYTES,
    _MAX_OUTBOUND_DOCUMENT_B64_CHARS,
    _MAX_OUTBOUND_DOCUMENT_BYTES,
    _MAX_OUTBOUND_MEDIA_B64_CHARS,
    _MAX_OUTBOUND_MEDIA_BYTES,
    _NUMERIC_ID_RE,
    _detect_image_magic,
    _map_tg_reaction_emoji,
    _parse_reply_id,
    _sanitize_document_filename,
    _sanitize_filename_stem,
    _sanitize_media_filename,
)
from .tg_api import TelegramApiError

if TYPE_CHECKING:
    from .plugin_main import TelegramPlugin

log = logging.getLogger("hakimi_plugin_telegram")

_MAX_OUTBOUND_VOICE_BYTES = 2 * 1024 * 1024
_MAX_OUTBOUND_SONG_BYTES = 25 * 1024 * 1024
_MAX_OUTBOUND_VOICE_B64_CHARS = ((_MAX_OUTBOUND_VOICE_BYTES + 2) // 3) * 4 + 64
_MAX_OUTBOUND_SONG_B64_CHARS = ((_MAX_OUTBOUND_SONG_BYTES + 2) // 3) * 4 + 64


def validate_config_id_list(raw: Any, *, field_name: str) -> set[str]:
    if not isinstance(raw, list | tuple):
        raise PluginRpcError("invalid_config", f"{field_name} must be a list")
    if len(raw) > _MAX_CONFIG_IDS:
        raise PluginRpcError("invalid_config", f"{field_name} exceeds limit")
    out: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not _NUMERIC_ID_RE.fullmatch(item):
            raise PluginRpcError("invalid_config", f"invalid id in {field_name}")
        out.add(item)
    return out


async def handle_chat_delivery(plugin: TelegramPlugin, params: dict[str, Any]) -> dict[str, Any]:
    _kind, chat_id = plugin._delivery_allowed(params)
    text = str(params.get("text") or "")
    if not text.strip():
        raise PluginRpcError("empty_message", "text is empty")
    reply_to = _parse_reply_id(params.get("reply_to"))
    try:
        msg_id = await plugin.api.send_message(
            chat_id,
            text,
            reply_to_message_id=reply_to,
        )
    except TelegramApiError as exc:
        raise PluginRpcError(exc.code, exc.description) from None
    plugin._tx_count += 1
    return {"message_id": msg_id}


async def handle_voice_delivery(plugin: TelegramPlugin, params: dict[str, Any]) -> dict[str, Any]:
    _kind, chat_id = plugin._delivery_allowed(params)
    title = str(params.get("title") or "").strip() or None
    kind_hint = str(params.get("kind_hint") or "").strip().lower()
    is_song = kind_hint == "song" or title is not None
    max_audio_bytes = _MAX_OUTBOUND_SONG_BYTES if is_song else _MAX_OUTBOUND_VOICE_BYTES
    max_b64_chars = _MAX_OUTBOUND_SONG_B64_CHARS if is_song else _MAX_OUTBOUND_VOICE_B64_CHARS

    raw_audio: bytes | None = None
    if isinstance(params.get("blob"), (bytes, bytearray)):
        raw_audio = bytes(params["blob"])
    elif isinstance(params.get("audio_b64"), str) and params["audio_b64"]:
        raw_b64 = params["audio_b64"]
        if len(raw_b64) > max_b64_chars:
            raise PluginRpcError("voice_payload_too_large", "audio exceeds outbound limit")
        try:
            raw_audio = base64.b64decode(raw_b64, validate=True)
        except (ValueError, binascii.Error):
            raise PluginRpcError("invalid_voice_audio", "invalid base64 audio") from None
    if not raw_audio:
        raise PluginRpcError("invalid_voice_audio", "empty audio payload")
    if len(raw_audio) > max_audio_bytes:
        raise PluginRpcError("voice_payload_too_large", "audio exceeds outbound limit")

    fmt = str(params.get("format") or "ogg_opus").strip()
    default_mime = (
        "audio/ogg" if fmt == "ogg_opus" else ("audio/mpeg" if fmt == "mp3" else f"audio/{fmt}")
    )
    mime_type = str(params.get("mime_type") or default_mime).strip()
    ext = re.sub(r"[^a-z0-9]", "", ("ogg" if fmt == "ogg_opus" else fmt).lower()) or "ogg"
    raw_dur_ms = params.get("duration_ms")
    duration_sec = (
        max(1, round(float(raw_dur_ms) / 1000.0))
        if isinstance(raw_dur_ms, int | float)
        and not isinstance(raw_dur_ms, bool)
        and raw_dur_ms > 0
        else None
    )
    reply_to = _parse_reply_id(params.get("reply_to"))
    blob_meta = params.get("blob_meta")
    blob_meta_fname = blob_meta.get("filename") if isinstance(blob_meta, dict) else None
    raw_blob_fname = blob_meta_fname or params.get("blob_filename")

    try:
        if is_song:
            safe_stem = _sanitize_filename_stem(title, default="song")
            if str(raw_blob_fname or "").strip():
                candidate = _sanitize_media_filename(
                    raw_blob_fname, default_stem=safe_stem, ext=ext
                )
                cand_stem = PurePosixPath(candidate).stem
                fname = f"{_sanitize_filename_stem(cand_stem, default=safe_stem)}.{ext}"
            else:
                fname = f"{safe_stem}.{ext}"
            msg_id = await plugin.api.send_audio(
                chat_id,
                raw_audio,
                filename=fname,
                mime_type=mime_type,
                title=title or "哈基米翻唱",
                performer="哈基米",
                duration=duration_sec,
                reply_to_message_id=reply_to,
            )
        else:
            fname = (
                _sanitize_media_filename(raw_blob_fname, default_stem="voice", ext=ext)
                if str(raw_blob_fname or "").strip()
                else f"voice.{ext}"
            )
            msg_id = await plugin.api.send_voice(
                chat_id,
                raw_audio,
                filename=fname,
                mime_type=mime_type,
                duration=duration_sec,
                reply_to_message_id=reply_to,
            )
    except TelegramApiError as exc:
        raise PluginRpcError(exc.code, exc.description) from None
    plugin._tx_count += 1
    return {"message_id": msg_id}


async def handle_media_delivery(plugin: TelegramPlugin, params: dict[str, Any]) -> dict[str, Any]:
    _kind, chat_id = plugin._delivery_allowed(params)
    raw_media: bytes | None = None
    if isinstance(params.get("blob"), (bytes, bytearray)):
        raw_media = bytes(params["blob"])
    elif isinstance(params.get("media_b64"), str) and params["media_b64"]:
        raw_b64 = params["media_b64"]
        if len(raw_b64) > _MAX_OUTBOUND_MEDIA_B64_CHARS:
            raise PluginRpcError("media_payload_too_large", "media exceeds 5 MiB limit")
        try:
            raw_media = base64.b64decode(raw_b64, validate=True)
        except (ValueError, binascii.Error):
            raise PluginRpcError("invalid_media_payload", "invalid base64 media") from None
    if not raw_media:
        raise PluginRpcError("invalid_media_payload", "empty media payload")
    if len(raw_media) > _MAX_OUTBOUND_MEDIA_BYTES:
        raise PluginRpcError("media_payload_too_large", "media exceeds 5 MiB limit")

    detected = _detect_image_magic(raw_media)
    if detected is None:
        raise PluginRpcError("unsupported_media_format", "unsupported image format")
    detected_mime, detected_ext = detected

    reply_to = _parse_reply_id(params.get("reply_to"))
    raw_media_kind = str(params.get("media_kind") or params.get("kind_hint") or "").strip().lower()
    default_stem = (
        "meme"
        if detected_ext == "gif"
        else (
            "sticker"
            if detected_ext == "webp"
            else (raw_media_kind if raw_media_kind in {"sticker", "card", "image"} else "image")
        )
    )
    blob_meta = params.get("blob_meta")
    blob_meta_fname = blob_meta.get("filename") if isinstance(blob_meta, dict) else None
    fname = _sanitize_media_filename(
        params.get("filename") or params.get("blob_filename") or blob_meta_fname,
        default_stem=default_stem,
        ext=detected_ext,
    )
    try:
        if detected_ext == "gif":
            msg_id = await plugin.api.send_animation(
                chat_id,
                raw_media,
                filename=fname,
                mime_type=detected_mime,
                reply_to_message_id=reply_to,
            )
        elif detected_ext == "webp":
            msg_id = await plugin.api.send_sticker(
                chat_id,
                raw_media,
                filename=fname,
                mime_type=detected_mime,
                reply_to_message_id=reply_to,
            )
        else:
            msg_id = await plugin.api.send_photo(
                chat_id,
                raw_media,
                filename=fname,
                mime_type=detected_mime,
                reply_to_message_id=reply_to,
            )
    except TelegramApiError as exc:
        raise PluginRpcError(exc.code, exc.description) from None
    plugin._tx_count += 1
    return {"message_id": msg_id}


async def handle_document_delivery(
    plugin: TelegramPlugin, params: dict[str, Any]
) -> dict[str, Any]:
    _kind, chat_id = plugin._delivery_allowed(params)
    raw_doc: bytes | None = None
    if isinstance(params.get("blob"), (bytes, bytearray)):
        raw_doc = bytes(params["blob"])
    elif isinstance(params.get("document_b64"), str) and params["document_b64"]:
        raw_b64 = params["document_b64"]
        if len(raw_b64) > _MAX_OUTBOUND_DOCUMENT_B64_CHARS:
            raise PluginRpcError("document_payload_too_large", "document exceeds 10 MiB limit")
        try:
            raw_doc = base64.b64decode(raw_b64, validate=True)
        except (ValueError, binascii.Error):
            raise PluginRpcError("invalid_document", "invalid base64 document") from None
    if not raw_doc:
        raise PluginRpcError("invalid_document", "empty document payload")
    if len(raw_doc) > _MAX_OUTBOUND_DOCUMENT_BYTES:
        raise PluginRpcError("document_payload_too_large", "document exceeds 10 MiB limit")

    blob_meta = params.get("blob_meta")
    blob_meta_fname = blob_meta.get("filename") if isinstance(blob_meta, dict) else None
    fname = _sanitize_document_filename(
        params.get("filename") or params.get("blob_filename") or blob_meta_fname
    )
    if fname is None:
        raise PluginRpcError("invalid_document_filename", "unsupported or unsafe document filename")

    raw_mime = str(params.get("mime_type") or "").strip()
    mime_type = raw_mime or mimetypes.guess_type(fname)[0] or "application/octet-stream"
    caption = str(params.get("caption") or "").strip()[:1024] or None
    reply_to = _parse_reply_id(params.get("reply_to"))

    try:
        msg_id = await plugin.api.send_document(
            chat_id,
            raw_doc,
            filename=fname,
            mime_type=mime_type,
            caption=caption,
            reply_to_message_id=reply_to,
        )
    except TelegramApiError as exc:
        raise PluginRpcError(exc.code, exc.description) from None
    plugin._tx_count += 1
    return {"message_id": msg_id}


async def handle_react_delivery(plugin: TelegramPlugin, params: dict[str, Any]) -> dict[str, Any]:
    _kind, chat_id = plugin._delivery_allowed(params)
    msg_id = _parse_reply_id(params.get("message_id"))
    if msg_id is None or msg_id <= 0:
        return {"applied": False}
    tg_emoji = _map_tg_reaction_emoji(params.get("emoji"), params.get("emoji_id"))
    if not tg_emoji:
        return {"applied": False}
    applied = await plugin.api.set_message_reaction(chat_id, msg_id, tg_emoji)
    return {"applied": bool(applied)}


async def handle_typing_delivery(plugin: TelegramPlugin, params: dict[str, Any]) -> dict[str, Any]:
    _kind, chat_id = plugin._delivery_allowed(params)
    await plugin.api.send_chat_action(chat_id, "typing")
    return {"ok": True}


async def handle_media_fetch(plugin: TelegramPlugin, params: dict[str, Any]) -> BlobResult:
    media_id = str(params.get("media_id") or "").strip()
    kind = params.get("kind")
    if (
        not media_id
        or kind not in ("image", "audio", "file")
        or not plugin._can_poll()
        or plugin._media_grants is None
        or not await plugin._media_grants.allows(kind, media_id)
    ):
        raise PluginRpcError("media_not_found", "unknown or unallowlisted media_id")
    # After a restart only the grant survives. Telegram supplies the file name.
    hint_kind, hint_name = plugin._media_registry.get(media_id, ("", ""))
    if hint_kind != kind:
        hint_name = ""
    raw_cap = params.get("max_bytes")
    cap = (
        min(max(1, int(raw_cap)), _MAX_FETCH_BYTES)
        if isinstance(raw_cap, int) and not isinstance(raw_cap, bool)
        else _MAX_FETCH_BYTES
    )
    try:
        raw_bytes, tg_name = await plugin.api.get_file_bytes(media_id, max_bytes=cap)
    except TelegramApiError as exc:
        raise PluginRpcError(exc.code, exc.description) from None
    fname = hint_name or tg_name
    guessed_mime = mimetypes.guess_type(fname)[0] or (
        "audio/ogg" if kind == "audio" else "application/octet-stream"
    )
    return BlobResult(
        data={"ok": True, "kind": kind},
        blob=raw_bytes,
        mime_type=guessed_mime,
        filename=fname,
    )


async def handle_config_update(plugin: TelegramPlugin, params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise PluginRpcError("invalid_config", "params must be an object")
    platform = params.get("platform")
    if platform is not None and str(platform) != "telegram":
        raise PluginRpcError("invalid_config", "platform mismatch")

    if params.get("reset_to_env") is True:
        plugin.allowed_groups = set(plugin._env_defaults["allowed_groups"])
        plugin.proactive_groups = set(plugin._env_defaults["proactive_groups"])
        plugin.allowed_users = set(plugin._env_defaults["allowed_users"])
        plugin.private_mode = plugin._env_defaults["private_mode"]
        plugin.memory_mirror_enabled = bool(plugin._env_defaults["memory_mirror_enabled"])
        plugin._config_source = "env"
    else:
        new_groups = (
            validate_config_id_list(params["allowed_groups"], field_name="allowed_groups")
            if "allowed_groups" in params
            else set(plugin.allowed_groups)
        )
        new_users = (
            validate_config_id_list(params["allowed_users"], field_name="allowed_users")
            if "allowed_users" in params
            else set(plugin.allowed_users)
        )
        if "proactive_groups" in params:
            raw_proactive = validate_config_id_list(
                params["proactive_groups"], field_name="proactive_groups"
            )
            new_proactive = raw_proactive & new_groups
        else:
            new_proactive = set(plugin.proactive_groups) & new_groups

        if "private_mode" in params:
            raw_mode = params["private_mode"]
            if raw_mode not in {"owner_only", "owner_and_allowlist"}:
                raise PluginRpcError("invalid_config", "invalid private_mode")
            new_mode: Literal["owner_only", "owner_and_allowlist"] = raw_mode
        else:
            new_mode = plugin.private_mode

        if "memory_mirror_enabled" in params:
            raw_mirror = params["memory_mirror_enabled"]
            if not isinstance(raw_mirror, bool):
                raise PluginRpcError("invalid_config", "memory_mirror_enabled must be bool")
            new_mirror = raw_mirror
        else:
            new_mirror = plugin.memory_mirror_enabled

        plugin.allowed_groups = new_groups
        plugin.proactive_groups = new_proactive
        plugin.allowed_users = new_users
        plugin.private_mode = new_mode
        plugin.memory_mirror_enabled = new_mirror
        plugin._config_source = "admin"

    # A config update can arrive while the previous socket's identity is
    # still cached or while this session is waiting to publish getMe.
    snapshot = plugin._status_snapshot(
        connected=plugin._tg_connected
        and plugin._poll_welcome is getattr(plugin.client, "welcome_payload", None)
    )
    if plugin.client.connected:
        # Queue the reset marker before any newly admitted env-only DM. The
        # kernel can then distinguish it from the previous admin allowlist.
        reset_id = params.get("config_reset_id")
        status = snapshot
        if params.get("reset_to_env") is True and isinstance(reset_id, str):
            status = {**snapshot, "config_reset_id": reset_id}
        with contextlib.suppress(Exception):
            await plugin.client.push_status(
                status,
                configuration_issue=plugin.client._configuration_issue,
            )
    else:
        plugin.client.set_status_cache(
            snapshot,
            configuration_issue=plugin.client._configuration_issue,
        )
    log.info(
        "event=tg_config_updated source=%s groups=%d proactive=%d users=%d private_mode=%s",
        plugin._config_source,
        len(plugin.allowed_groups),
        len(plugin.proactive_groups),
        len(plugin.allowed_users),
        plugin.private_mode,
    )
    return {
        "applied": True,
        "source": plugin._config_source,
        "status": snapshot,
    }
