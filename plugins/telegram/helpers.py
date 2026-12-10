"""Constants and pure formatting/sanitization helpers for the Telegram remote plugin."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from hakimi_plugin_sdk.bili_common import extract_url_bvid

_MAX_SEEN_MEDIA_IDS = 512
_MAX_FETCH_BYTES = 20 * 1024 * 1024
_MAX_PHOTO_FILE_BYTES = 20 * 1024 * 1024
_MAX_OUTBOUND_MEDIA_BYTES = 5 * 1024 * 1024
_MAX_OUTBOUND_MEDIA_B64_CHARS = ((_MAX_OUTBOUND_MEDIA_BYTES + 2) // 3) * 4 + 64
_MAX_OUTBOUND_DOCUMENT_BYTES = 10 * 1024 * 1024
_MAX_OUTBOUND_DOCUMENT_B64_CHARS = ((_MAX_OUTBOUND_DOCUMENT_BYTES + 2) // 3) * 4 + 64
_ALLOWED_OUTBOUND_DOCUMENT_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".md",
        ".markdown",
        ".txt",
        ".log",
        ".csv",
        ".tsv",
        ".json",
        ".jsonl",
        ".html",
        ".htm",
        ".xml",
        ".yaml",
        ".yml",
        ".xlsx",
        ".docx",
        ".pptx",
        ".zip",
    }
)
_MAX_TEXT_CHARS = 24000
_MAX_QUOTED_TEXT_CHARS = 2000
_MAX_INBOUND_IMAGES = 2
_MAX_INBOUND_FILES = 2
_MAX_INBOUND_AUDIOS = 4
_AUDIO_CMD_PREFIXES = ("/学歌", "/learn-song")
_ALLOWED_AUDIO_EXTENSIONS = frozenset(
    {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".opus", ".aac", ".webm"}
)
_NUMERIC_ID_RE = re.compile(r"^-?[0-9]{1,24}\Z")
_MAX_CONFIG_IDS = 100
_TELEGRAM_CAPABILITIES: tuple[str, ...] = (
    "voice",
    "voice_blob",
    "reply_anchor",
    "proactive_speak",
    "sticker",
    "rich_card",
    "document",
    "emoji_like",
    "typing",
    "quick_ack",
    "media_blob",
)
_B23_PATH_RE = re.compile(r"^/[A-Za-z0-9]{1,32}\Z")
_TG_REACTION_EMOJI_MAP: dict[str, str] = {
    "👍": "👍",
    "❤": "❤",
    "🔥": "🔥",
    "👏": "👏",
    "🎉": "🎉",
    "🤔": "🤔",
    "👀": "👀",
    "😭": "😭",
    "💯": "💯",
    "🤣": "🤣",
    "🥰": "🥰",
    "🤩": "🤩",
    "😴": "😴",
    "😂": "🤣",
    "🐱": "🥰",
    "✨": "🤩",
    "💤": "😴",
}
_TG_EMOJI_ID_FALLBACK: dict[str, str] = {
    "76": "👍",
    "128077": "👍",
    "66": "❤",
    "128514": "🤣",
    "128079": "👏",
    "128293": "🔥",
    "127881": "🎉",
    "129300": "🤔",
    "128064": "👀",
    "128557": "😭",
    "128175": "💯",
    "128049": "🥰",
    "10024": "🤩",
    "128164": "😴",
}


def _detect_image_magic(raw: bytes) -> tuple[str, str] | None:
    """Detect supported outbound image magic bytes and return ``(mime_type, ext)``."""
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def _sanitize_media_filename(raw_name: Any, *, default_stem: str, ext: str) -> str:
    candidate = PurePosixPath(str(raw_name or "").replace("\\", "/")).name.strip()
    candidate = re.sub(r"[\r\n\x00-\x1f/\\]", "", candidate)[:120].strip(".")
    if not candidate:
        return f"{default_stem}.{ext}"
    suffix = PurePosixPath(candidate.lower()).suffix.lstrip(".")
    valid_exts = {ext, "jpeg"} if ext == "jpg" else {ext}
    if suffix in valid_exts:
        return candidate
    stem = PurePosixPath(candidate).stem[:100].strip(".") or default_stem
    return f"{stem}.{ext}"


def _sanitize_filename_stem(raw: Any, *, default: str) -> str:
    cleaned = re.sub(r"[\r\n\x00-\x1f/\\\"<>:|?*]+", "_", str(raw or "")).strip(" ._")
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip(" ._")[:100]
    return cleaned or default


def _sanitize_document_filename(raw_name: Any) -> str | None:
    """Validate and sanitize an outbound document basename against the extension allowlist."""
    candidate = PurePosixPath(str(raw_name or "").replace("\\", "/")).name.strip()
    candidate = re.sub(r"[\r\n\x00-\x1f\x7f/\\<>:\"|?*]+", "_", candidate)[:120].strip()
    if not candidate or candidate in {".", ".."} or candidate.startswith(".") or ".." in candidate:
        return None
    suffix = PurePosixPath(candidate.lower()).suffix
    if suffix not in _ALLOWED_OUTBOUND_DOCUMENT_EXTENSIONS:
        return None
    return candidate


def _map_tg_reaction_emoji(emoji: Any, emoji_id: Any) -> str | None:
    """Map inbound emoji / emoji_id onto Telegram's free reaction emoji allowlist."""
    raw_emoji = emoji.replace("\ufe0f", "").strip() if isinstance(emoji, str) else ""
    if raw_emoji:
        return _TG_REACTION_EMOJI_MAP.get(raw_emoji)
    if emoji_id is not None:
        return _TG_EMOJI_ID_FALLBACK.get(str(emoji_id).strip())
    return None


def _parse_id_set(raw: str | None) -> set[str]:
    out: set[str] = set()
    if not raw:
        return out
    for part in str(raw).replace(";", ",").replace("\n", ",").split(","):
        tok = part.strip()
        if not tok:
            continue
        if ":" in tok:
            plat, _, ident = tok.partition(":")
            if plat.strip().lower() == "telegram":
                tok = ident.strip()
        if _NUMERIC_ID_RE.fullmatch(tok):
            out.add(tok)
    return out


def _utf16_slice(text: str, offset: int, length: int) -> str:
    """Slice Python str using Telegram Bot API UTF-16 code unit offsets."""
    if offset < 0 or length <= 0:
        return ""
    encoded = text.encode("utf-16-le")
    start = offset * 2
    end = (offset + length) * 2
    if start >= len(encoded):
        return ""
    return encoded[start:end].decode("utf-16-le", errors="ignore")


def _parse_reply_id(raw: Any) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if re.fullmatch(r"[0-9]{1,20}", text):
        return int(text)
    return None


def _guess_audio_ext(mime_type: str, fallback: str = "ogg") -> str:
    low = (mime_type or "").lower()
    if "mpeg" in low or "mp3" in low:
        return "mp3"
    if "wav" in low:
        return "wav"
    if "flac" in low:
        return "flac"
    if "mp4" in low or "m4a" in low:
        return "m4a"
    if "aac" in low:
        return "aac"
    if "webm" in low:
        return "webm"
    if "ogg" in low or "opus" in low:
        return "ogg"
    return fallback


def _is_learn_song_caption(text: str) -> bool:
    stripped = (text or "").strip().lower()
    for prefix in _AUDIO_CMD_PREFIXES:
        if (
            stripped == prefix
            or stripped.startswith(prefix + " ")
            or stripped.startswith(prefix + "@")
        ):
            return True
    return False


def _format_sender_name(sender: dict[str, Any] | None, fallback_id: str = "") -> str:
    if not isinstance(sender, dict):
        cleaned = re.sub(r"[\r\n\[\]]", " ", str(fallback_id or "")).strip()
        return cleaned[:80] or "群友"
    first_name = str(sender.get("first_name") or "").strip()
    last_name = str(sender.get("last_name") or "").strip()
    raw = (
        f"{first_name} {last_name}".strip()
        if first_name or last_name
        else str(sender.get("username") or fallback_id or "群友")
    )
    return re.sub(r"[\r\n\[\]]", " ", raw).strip()[:80] or "群友"


def _extract_bili_entity_urls(entities: list[dict[str, Any]], existing_text: str) -> list[str]:
    """Extract canonical Bilibili video or b23.tv URLs hidden inside Telegram text_link entities."""
    out: list[str] = []
    seen: set[str] = set()
    for ent in entities:
        if not isinstance(ent, dict) or ent.get("type") != "text_link":
            continue
        raw_url = ent.get("url")
        if not isinstance(raw_url, str):
            continue
        cleaned = raw_url.strip()
        if not cleaned or len(cleaned) > 1024:
            continue
        bvid = extract_url_bvid(cleaned)
        if bvid:
            canonical = f"https://www.bilibili.com/video/{bvid}"
            if bvid not in existing_text and canonical not in seen:
                seen.add(canonical)
                out.append(canonical)
        else:
            try:
                parsed = urlsplit(cleaned)
                port = parsed.port
            except ValueError:
                continue
            if (
                parsed.scheme in {"https", "http"}
                and (parsed.hostname or "").lower() == "b23.tv"
                and not parsed.username
                and not parsed.password
                and (
                    (parsed.scheme == "https" and port in {None, 443})
                    or (parsed.scheme == "http" and port in {None, 80})
                )
                and _B23_PATH_RE.fullmatch(parsed.path)
            ):
                canonical = f"https://b23.tv{parsed.path}"
                if canonical not in existing_text and canonical not in seen:
                    seen.add(canonical)
                    out.append(canonical)
        if len(out) >= 3:
            break
    return out
