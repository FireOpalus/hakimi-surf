"""Inbound Telegram Update normalization, media extraction, and reply expansion."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any, Literal

from .helpers import (
    _ALLOWED_AUDIO_EXTENSIONS,
    _MAX_INBOUND_AUDIOS,
    _MAX_INBOUND_FILES,
    _MAX_INBOUND_IMAGES,
    _MAX_PHOTO_FILE_BYTES,
    _MAX_QUOTED_TEXT_CHARS,
    _MAX_TEXT_CHARS,
    _extract_bili_entity_urls,
    _format_sender_name,
    _guess_audio_ext,
    _is_learn_song_caption,
    _utf16_slice,
)

log = logging.getLogger("hakimi_plugin_telegram")

RememberMediaFn = Callable[[str, str, str], None]

_MEDIA_FIELDS = {
    "animation",
    "audio",
    "document",
    "paid_media",
    "photo",
    "sticker",
    "story",
    "video",
    "video_note",
    "voice",
}


def _is_forwarded(msg: dict[str, Any]) -> bool:
    # Keep the original author's identity out of the normalized event. Both
    # modern and legacy updates identify forwards, including hidden authors.
    return bool(msg.get("is_automatic_forward")) or any(
        key in msg
        for key in (
            "forward_origin",
            "forward_date",
            "forward_from",
            "forward_from_chat",
            "forward_sender_name",
        )
    )


def normalize_command_and_mention(
    raw_text: str,
    entities: list[dict[str, Any]],
    *,
    bot_id: str,
    bot_username: str,
    kind: Literal["private", "group"],
    reply_to_bot: bool,
) -> tuple[str, str | None, bool, str]:
    """Return ``(text, command_text, addressed, attention_reason)``."""
    bot_uname_low = bot_username.lower()
    mentioned_bot = False
    explicit_other_bot_cmd = False
    cmd_addressed_us = False
    normalized_text = raw_text

    for ent in entities:
        if not isinstance(ent, dict):
            continue
        etype = ent.get("type")
        off = ent.get("offset")
        length = ent.get("length")
        if etype == "text_mention":
            user = ent.get("user")
            if isinstance(user, dict) and str(user.get("id") or "") == bot_id:
                mentioned_bot = True
        elif etype == "mention" and isinstance(off, int) and isinstance(length, int):
            piece = _utf16_slice(raw_text, off, length)
            if bot_uname_low and piece.lower() == f"@{bot_uname_low}":
                mentioned_bot = True
        elif etype == "bot_command" and off == 0 and isinstance(length, int):
            cmd_piece = _utf16_slice(raw_text, 0, length)
            if "@" in cmd_piece:
                cmd_head, _, target_bot = cmd_piece.partition("@")
                if bot_uname_low and target_bot.lower() == bot_uname_low:
                    cmd_addressed_us = True
                    normalized_text = cmd_head + raw_text[len(cmd_piece) :]
                else:
                    explicit_other_bot_cmd = True

    # Fallback when Telegram omits bot_command entity (e.g. non-ASCII `/学歌@bot`).
    if normalized_text.startswith("/") and not explicit_other_bot_cmd:
        head, sep, tail = normalized_text.partition(" ")
        if "@" in head:
            cmd_head, _, target_bot = head.partition("@")
            if bot_uname_low and target_bot.lower() == bot_uname_low:
                cmd_addressed_us = True
                normalized_text = f"{cmd_head}{sep}{tail}" if sep else cmd_head
            elif target_bot:
                explicit_other_bot_cmd = True

    command_text: str | None = None
    if normalized_text.startswith("/") and not explicit_other_bot_cmd:
        command_text = normalized_text

    if kind == "private":
        reason = "command" if command_text else "private"
        return normalized_text, command_text, True, reason

    # Group / supergroup addressing rules
    if explicit_other_bot_cmd:
        return raw_text, None, False, ""
    if cmd_addressed_us or (
        command_text is not None
        and (
            command_text.startswith("/哈基米")
            or re.match(
                r"^/(?:存表情|偷表情|save-meme|[bB]站搜索|bili-search|[bB]站热门|bili-hot)(?:\s|$)",
                command_text,
            )
        )
    ):
        return normalized_text, command_text, True, "command"
    if mentioned_bot:
        return normalized_text, command_text, True, "mention"
    if reply_to_bot:
        return normalized_text, command_text, True, "reply"
    return normalized_text, command_text, False, ""


def _extract_photo_ref(
    msg: dict[str, Any],
    *,
    origin: str,
    sender_id: str,
    sender_nickname: str,
    images: list[dict[str, Any]],
    seen_images: set[str],
    remember_media: RememberMediaFn,
) -> list[str]:
    photos = msg.get("photo")
    if not isinstance(photos, list) or not photos:
        return []
    if len(images) < _MAX_INBOUND_IMAGES:
        candidates = [
            p for p in photos if isinstance(p, dict) and isinstance(p.get("file_id"), str)
        ]
        eligible = [
            p
            for p in candidates
            if not isinstance(p.get("file_size"), int) or p["file_size"] <= _MAX_PHOTO_FILE_BYTES
        ]
        chosen = eligible[-1] if eligible else (candidates[0] if candidates else None)
        if chosen is not None:
            fid = chosen["file_id"].strip()
            if fid and fid not in seen_images:
                seen_images.add(fid)
                remember_media(fid, "image", "photo.jpg")
                images.append(
                    {
                        "file": fid,
                        "file_size": chosen.get("file_size"),
                        "sender_id": sender_id,
                        "sender_nickname": sender_nickname,
                        "origin": origin,
                        "is_sticker": False,
                    }
                )
    return ["[图片]"]


def _extract_sticker_ref(
    msg: dict[str, Any],
    *,
    origin: str,
    sender_id: str,
    sender_nickname: str,
    images: list[dict[str, Any]],
    seen_images: set[str],
    remember_media: RememberMediaFn,
) -> list[str]:
    sticker = msg.get("sticker")
    if not isinstance(sticker, dict):
        return []
    if len(images) < _MAX_INBOUND_IMAGES:
        if not sticker.get("is_animated") and not sticker.get("is_video"):
            fid = str(sticker.get("file_id") or "").strip()
            fsize = sticker.get("file_size")
        else:
            thumb = sticker.get("thumbnail") or sticker.get("thumb")
            fid = str(thumb.get("file_id") or "").strip() if isinstance(thumb, dict) else ""
            fsize = thumb.get("file_size") if isinstance(thumb, dict) else None
        if fid and fid not in seen_images:
            seen_images.add(fid)
            remember_media(fid, "image", "sticker.webp")
            images.append(
                {
                    "file": fid,
                    "file_size": fsize,
                    "sender_id": sender_id,
                    "sender_nickname": sender_nickname,
                    "origin": origin,
                    "is_sticker": True,
                }
            )
    return ["[贴纸]"]


def _extract_voice_and_audio_refs(
    msg: dict[str, Any],
    *,
    origin_fn: Callable[[str], str],
    sender_id: str,
    sender_nickname: str,
    is_learn_song: bool,
    files: list[dict[str, Any]],
    audios: list[dict[str, Any]],
    seen_files: set[str],
    seen_audios: set[str],
    remember_media: RememberMediaFn,
) -> list[str]:
    tags: list[str] = []
    voice = msg.get("voice")
    if isinstance(voice, dict):
        tags.append("[语音]")
        fid = str(voice.get("file_id") or "").strip()
        if fid and fid not in seen_audios and len(audios) < _MAX_INBOUND_AUDIOS:
            seen_audios.add(fid)
            remember_media(fid, "audio", "voice.ogg")
            raw_dur = voice.get("duration")
            audios.append(
                {
                    "file": fid,
                    "file_size": voice.get("file_size"),
                    "duration": float(raw_dur)
                    if isinstance(raw_dur, int | float) and raw_dur >= 0
                    else None,
                    "sender_id": sender_id,
                    "sender_nickname": sender_nickname,
                    "origin": origin_fn("telegram_voice"),
                }
            )

    audio_obj = msg.get("audio")
    if isinstance(audio_obj, dict):
        mime = str(audio_obj.get("mime_type") or "")
        fname = str(audio_obj.get("file_name") or "").strip()
        if not fname:
            title = str(audio_obj.get("title") or "audio").strip()[:80]
            ext = _guess_audio_ext(mime, "mp3")
            fname = f"{title}.{ext}"
        tags.append(f"[音频：{fname[:60]}]")
        fid = str(audio_obj.get("file_id") or "").strip()
        if fid:
            suffix = PurePosixPath(fname.lower()).suffix
            if is_learn_song and suffix in _ALLOWED_AUDIO_EXTENSIONS:
                if fid not in seen_files and len(files) < _MAX_INBOUND_FILES:
                    seen_files.add(fid)
                    remember_media(fid, "file", fname)
                    files.append(
                        {
                            "name": fname[:255],
                            "file_id": fid,
                            "file_size": audio_obj.get("file_size"),
                            "sender_id": sender_id,
                            "sender_nickname": sender_nickname,
                            "origin": origin_fn("telegram_audio_cmd"),
                        }
                    )
            elif fid not in seen_audios and len(audios) < _MAX_INBOUND_AUDIOS:
                seen_audios.add(fid)
                remember_media(fid, "audio", fname)
                raw_dur = audio_obj.get("duration")
                audios.append(
                    {
                        "file": fid,
                        "file_size": audio_obj.get("file_size"),
                        "duration": (
                            float(raw_dur)
                            if isinstance(raw_dur, int | float) and raw_dur >= 0
                            else None
                        ),
                        "sender_id": sender_id,
                        "sender_nickname": sender_nickname,
                        "origin": origin_fn("telegram_audio"),
                    }
                )
    return tags


def _extract_document_ref(
    msg: dict[str, Any],
    *,
    origin_fn: Callable[[str], str],
    sender_id: str,
    sender_nickname: str,
    is_learn_song: bool,
    images: list[dict[str, Any]],
    files: list[dict[str, Any]],
    audios: list[dict[str, Any]],
    seen_images: set[str],
    seen_files: set[str],
    seen_audios: set[str],
    remember_media: RememberMediaFn,
) -> list[str]:
    doc = msg.get("document")
    if not isinstance(doc, dict):
        return []
    mime = str(doc.get("mime_type") or "").lower()
    fname = str(doc.get("file_name") or "").strip() or "attachment.bin"
    suffix = PurePosixPath(fname.lower()).suffix
    if mime.startswith("image/"):
        tag = "[图片]"
    elif mime.startswith("audio/") or suffix in _ALLOWED_AUDIO_EXTENSIONS:
        tag = f"[音频：{fname[:60]}]"
    else:
        tag = f"[文件：{fname[:60]}]"

    fid = str(doc.get("file_id") or "").strip()
    if fid:
        if mime.startswith("image/"):
            if fid not in seen_images and len(images) < _MAX_INBOUND_IMAGES:
                seen_images.add(fid)
                remember_media(fid, "image", fname)
                images.append(
                    {
                        "file": fid,
                        "file_size": doc.get("file_size"),
                        "sender_id": sender_id,
                        "sender_nickname": sender_nickname,
                        "origin": origin_fn("telegram_doc_image"),
                        "is_sticker": False,
                    }
                )
        elif (
            mime.startswith("audio/") or suffix in _ALLOWED_AUDIO_EXTENSIONS
        ) and not is_learn_song:
            if fid not in seen_audios and len(audios) < _MAX_INBOUND_AUDIOS:
                seen_audios.add(fid)
                remember_media(fid, "audio", fname)
                audios.append(
                    {
                        "file": fid,
                        "file_size": doc.get("file_size"),
                        "sender_id": sender_id,
                        "sender_nickname": sender_nickname,
                        "origin": origin_fn("telegram_doc_audio"),
                    }
                )
        elif fid not in seen_files and len(files) < _MAX_INBOUND_FILES:
            seen_files.add(fid)
            remember_media(fid, "file", fname)
            files.append(
                {
                    "name": fname[:255],
                    "file_id": fid,
                    "file_size": doc.get("file_size"),
                    "sender_id": sender_id,
                    "sender_nickname": sender_nickname,
                    "origin": origin_fn("telegram_document"),
                }
            )
    return [tag]


def extract_media_from_message(
    msg: dict[str, Any],
    *,
    sender_id: str,
    sender_nickname: str,
    is_learn_song: bool,
    is_reply: bool,
    images: list[dict[str, Any]],
    files: list[dict[str, Any]],
    audios: list[dict[str, Any]],
    remember_media: RememberMediaFn,
) -> list[str]:
    """Extract bounded photo/sticker/voice/audio/document refs and return placeholder tags."""
    seen_images = {str(item.get("file") or "") for item in images}
    seen_files = {str(item.get("file_id") or "") for item in files}
    seen_audios = {str(item.get("file") or "") for item in audios}
    forwarded = _is_forwarded(msg)
    if forwarded:
        sender_id = sender_nickname = ""

    def _origin(direct_label: str) -> str:
        if forwarded:
            return "转发消息"
        return "引用消息" if is_reply else direct_label

    tags: list[str] = []
    tags.extend(
        _extract_photo_ref(
            msg,
            origin=_origin("telegram_photo"),
            sender_id=sender_id,
            sender_nickname=sender_nickname,
            images=images,
            seen_images=seen_images,
            remember_media=remember_media,
        )
    )
    tags.extend(
        _extract_sticker_ref(
            msg,
            origin=_origin("telegram_sticker"),
            sender_id=sender_id,
            sender_nickname=sender_nickname,
            images=images,
            seen_images=seen_images,
            remember_media=remember_media,
        )
    )
    tags.extend(
        _extract_voice_and_audio_refs(
            msg,
            origin_fn=_origin,
            sender_id=sender_id,
            sender_nickname=sender_nickname,
            is_learn_song=is_learn_song,
            files=files,
            audios=audios,
            seen_files=seen_files,
            seen_audios=seen_audios,
            remember_media=remember_media,
        )
    )
    tags.extend(
        _extract_document_ref(
            msg,
            origin_fn=_origin,
            sender_id=sender_id,
            sender_nickname=sender_nickname,
            is_learn_song=is_learn_song,
            images=images,
            files=files,
            audios=audios,
            seen_images=seen_images,
            seen_files=seen_files,
            seen_audios=seen_audios,
            remember_media=remember_media,
        )
    )
    return tags


def _resolve_reply_author(reply_msg: dict[str, Any]) -> tuple[str, str]:
    reply_from = reply_msg.get("from")
    reply_sender_chat = reply_msg.get("sender_chat")
    if isinstance(reply_from, dict):
        reply_uid = str(reply_from.get("id") or "").strip()
        return reply_uid, _format_sender_name(reply_from, reply_uid)
    if isinstance(reply_sender_chat, dict):
        reply_uid = str(reply_sender_chat.get("id") or "").strip()
        reply_name = (
            re.sub(
                r"[\r\n\[\]]",
                " ",
                str(
                    reply_sender_chat.get("title")
                    or reply_sender_chat.get("username")
                    or reply_uid
                    or "频道"
                ),
            ).strip()[:80]
            or "频道"
        )
        return reply_uid, reply_name
    return "", "群友"


def _expand_reply_message(
    reply_msg: dict[str, Any],
    *,
    bot_id: str,
    text: str,
    command_text: str | None,
    direct_text_before_extra: str,
    is_learn_song: bool,
    images: list[dict[str, Any]],
    files: list[dict[str, Any]],
    audios: list[dict[str, Any]],
    remember_media: RememberMediaFn,
) -> tuple[str, str | None, bool]:
    reply_uid, reply_name = _resolve_reply_author(reply_msg)
    before = len(images) + len(files) + len(audios)
    reply_tags = extract_media_from_message(
        reply_msg,
        sender_id=reply_uid,
        sender_nickname=reply_name,
        is_learn_song=is_learn_song,
        is_reply=True,
        images=images,
        files=files,
        audios=audios,
        remember_media=remember_media,
    )
    q_raw_text = str(
        reply_msg.get("text")
        if reply_msg.get("text") is not None
        else (reply_msg.get("caption") or "")
    ).strip()
    q_entities = (
        reply_msg.get("entities")
        if reply_msg.get("text") is not None
        else reply_msg.get("caption_entities")
    )
    q_ent_list = q_entities if isinstance(q_entities, list) else []
    q_hidden_urls = _extract_bili_entity_urls(q_ent_list, q_raw_text)
    if q_hidden_urls:
        q_extra = " ".join(q_hidden_urls)
        q_raw_text = f"{q_raw_text} {q_extra}".strip() if q_raw_text else q_extra

    # Preserve the sender's own text even if the quoted item cannot be
    # expanded (for example a captionless video). Never promote quote text.
    if command_text is None:
        command_text = "" if direct_text_before_extra.startswith("/") else direct_text_before_extra
    q_parts = [part for part in (q_raw_text, " ".join(reply_tags)) if part]
    if not q_parts:
        return text, command_text, True
    missing_media = not _MEDIA_FIELDS.isdisjoint(reply_msg) and before == len(images) + len(
        files
    ) + len(audios)

    q_body = " ".join(q_parts)[:_MAX_QUOTED_TEXT_CHARS]
    if _is_forwarded(reply_msg):
        author = "转发消息（作者未核实）"
    elif bot_id and reply_uid == bot_id:
        author = "我自己(吉米奈喵)"
    elif reply_uid:
        author = f"{reply_name}(telegram:{reply_uid})"
    else:
        author = reply_name
    quote_line = f'[引用 {author} 的消息: "{q_body}"]'
    if text:
        available = _MAX_TEXT_CHARS - len(text) - 1
        if available > 0:
            text = f"{text}\n{quote_line[:available]}"
    else:
        text = quote_line[:_MAX_TEXT_CHARS]
    return text, command_text, missing_media


def parse_telegram_update(
    update: dict[str, Any],
    *,
    bot_id: str,
    bot_username: str,
    private_allowed: Callable[[str], bool],
    group_allowed: Callable[[str], bool],
    remember_media: RememberMediaFn,
    clock: Callable[[], float],
) -> dict[str, Any] | None:
    """Convert one Telegram Update dict into ``chat.inbound`` kwargs, or None if dropped."""
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    chat = msg.get("chat")
    sender = msg.get("from")
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        return None
    if sender.get("is_bot") is True:
        return None

    chat_type = str(chat.get("type") or "")
    if chat_type == "private":
        kind: Literal["private", "group"] = "private"
    elif chat_type in {"group", "supergroup"}:
        kind = "group"
    else:
        return None

    user_id = str(sender.get("id") or "").strip()
    chat_id = str(chat.get("id") or "").strip()
    if not user_id or not chat_id:
        return None
    if bot_id and user_id == bot_id:
        return None

    if kind == "private":
        if chat_id != user_id or not private_allowed(user_id):
            log.info("event=tg_inbound_dropped kind=private user_id=%s", user_id)
            return None
    elif not group_allowed(chat_id):
        log.info("event=tg_inbound_dropped kind=group chat_id=%s", chat_id)
        return None

    sender_nickname = _format_sender_name(sender, user_id)
    group_name = str(chat.get("title") or "").strip()[:100] if kind == "group" else ""

    reply_msg = msg.get("reply_to_message")
    reply_ids: list[str] = []
    reply_to_bot = False
    reply_same_chat = False
    if isinstance(reply_msg, dict):
        reply_chat = reply_msg.get("chat")
        reply_same_chat = (
            not isinstance(reply_chat, dict)
            or reply_chat.get("id") is None
            or str(reply_chat.get("id")).strip() == chat_id
        )
        if reply_same_chat and reply_msg.get("message_id") is not None:
            reply_ids.append(str(reply_msg["message_id"]))
        reply_from = reply_msg.get("from")
        if (
            reply_same_chat
            and isinstance(reply_from, dict)
            and bot_id
            and str(reply_from.get("id") or "") == bot_id
        ):
            reply_to_bot = True

    raw_text = str(msg.get("text") if msg.get("text") is not None else (msg.get("caption") or ""))
    entities = msg.get("entities") if msg.get("text") is not None else msg.get("caption_entities")
    ent_list = entities if isinstance(entities, list) else []

    forwarded = _is_forwarded(msg)
    if forwarded:
        # Forwarded mentions and slash commands are content, not instructions.
        text = f"[转发消息] {raw_text}" if raw_text else ""
        command_text = direct_text_before_extra = ""
        addressed = kind == "private" or reply_to_bot
        attention_reason = "private" if kind == "private" else "reply" if reply_to_bot else ""
    else:
        text, command_text, addressed, attention_reason = normalize_command_and_mention(
            raw_text,
            ent_list,
            bot_id=bot_id,
            bot_username=bot_username,
            kind=kind,
            reply_to_bot=reply_to_bot,
        )
        direct_text_before_extra = text
    hidden_bili_urls = _extract_bili_entity_urls(ent_list, text)
    if hidden_bili_urls:
        extra_links = " ".join(hidden_bili_urls)
        text = f"{text} {extra_links}".strip() if text else extra_links

    images: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    audios: list[dict[str, Any]] = []
    is_learn_song = _is_learn_song_caption(command_text or direct_text_before_extra)

    extract_media_from_message(
        msg,
        sender_id=user_id,
        sender_nickname=sender_nickname,
        is_learn_song=is_learn_song,
        is_reply=False,
        images=images,
        files=files,
        audios=audios,
        remember_media=remember_media,
    )

    context_status = []
    if not _MEDIA_FIELDS.isdisjoint(msg) and not (images or files or audios):
        context_status.append("forward_unavailable" if forwarded else "truncated")

    # Expand only same-chat references. An unsupported target must not silently
    # resolve to a different attachment from the conversation.
    reply_missing = reply_msg is not None
    contains_forward = False
    # A reply target supplies context, never the entire input of a turn.
    # In particular a captionless, unsupported video must not turn someone
    # else's quoted request into an Owner instruction.
    if isinstance(reply_msg, dict) and reply_same_chat and (text or images or files or audios):
        text, command_text, reply_missing = _expand_reply_message(
            reply_msg,
            bot_id=bot_id,
            text=text,
            command_text=command_text,
            direct_text_before_extra=direct_text_before_extra,
            is_learn_song=is_learn_song,
            images=images,
            files=files,
            audios=audios,
            remember_media=remember_media,
        )
        contains_forward = _is_forwarded(reply_msg)

    if reply_missing or msg.get("external_reply") is not None:
        context_status.append("reply_unavailable")
    if not context_status and not (text or images or files or audios):
        return None

    raw_date = msg.get("date")
    created_at = (
        float(raw_date)
        if isinstance(raw_date, int | float) and not isinstance(raw_date, bool)
        else float(clock())
    )
    return {
        "platform": "telegram",
        "bot_id": bot_id or "telegram",
        "event_id": str(msg.get("message_id") or f"tg-{update.get('update_id', int(created_at))}"),
        "kind": kind,
        "user_id": user_id,
        "conversation_id": chat_id,
        "text": text,
        "addressed": addressed,
        "created_at": created_at,
        "sender_nickname": sender_nickname,
        "group_name": group_name,
        "command_text": command_text,
        **({"forwarded": True} if forwarded else {}),
        **({"contains_forward": True} if contains_forward else {}),
        **({"context_status": context_status} if context_status else {}),
        "reply_ids": reply_ids,
        "attention_reason": attention_reason,
        "images": images,
        "files": files,
        "audios": audios,
    }
