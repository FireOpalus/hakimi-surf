"""Colab Whisper long-video (>15 min, no-subtitle) transcription pipeline helpers.

Keeps `video_watch.py` concise while handling:
- Strict `whisper_transcribe` job payload validation
- 7-day SQLite/Vault transcript cache lookup
- Audio + 3x3 `videoshot` JPEG staging (CN NAS primary, `song_finder` anonymous fallback)
- Ephemeral Drive `Hakimi_Songs/cache/` staging + guaranteed cleanup in `finally`
- Async completion synthesis (Gemini screen + generate) and chat/patrol backflow
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import logging
import math
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from hakimi_plugin_sdk.bili_http import build_watched_event_payload

from .bot_server import is_persona_owner
from .media import ModelImage
from .modules.actions import ActionCall, NoArgs
from .modules.base import sanitize_sensor_text
from .roaming_logger import redact_public_summary
from .security import Rejected, authorize, clean_text, configured_secrets, safe_output
from .social_speak import resolve_social_message, speak_proactive
from .song_drive import (
    MAX_CACHE_UPLOAD_BYTES,
    SongDriveStore,
    sanitize_drive_filename,
    validate_drive_id,
)
from .song_remote import song_finder_online
from .song_schemas import SONG_FINDER_FETCH_ACTION, SONG_FINDER_PLUGIN_ID

log = logging.getLogger("hakimi")

WHISPER_JOB_TYPE = "whisper_transcribe"
WHISPER_DEFAULT_GPU = "L4"
WHISPER_FALLBACK_GPUS: tuple[str, ...] = ("T4",)
WHISPER_ALLOWED_GPUS: tuple[str, ...] = ("L4", "T4", "A100")
WHISPER_TIMEOUT_SECONDS = 1200

WHISPER_CACHE_TTL_SECONDS = 7 * 86400.0
WHISPER_ACTIVE_DEDUPE_SECONDS = 30 * 60.0
WHISPER_MAX_SEGMENTS = 1200
WHISPER_MAX_TRANSCRIPT_CHARS = 48_000
WHISPER_MAX_AUDIO_BYTES = min(60 * 1024 * 1024, MAX_CACHE_UPLOAD_BYTES)
WHISPER_MAX_NAS_CHUNKS = 512
WHISPER_MAX_STORYBOARD_BYTES = 262_144
WHISPER_NOTE = "原片音频经 Colab Whisper 转写带时间戳文本，并附带 3x3 关键帧拼图（如可用）"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_MEDIA_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")
_BVID_RE = re.compile(r"^BV[1-9A-HJ-NP-Za-km-z]{10}\Z")
_SAFE_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,48}\Z")
_MIME_TO_EXT = {
    "audio/mp3": ".mp3",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
}

WHISPER_TASKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS video_whisper_tasks (
 id TEXT PRIMARY KEY,
 colab_job_id TEXT UNIQUE,
 bvid TEXT NOT NULL,
 page INTEGER NOT NULL DEFAULT 1,
 lane TEXT NOT NULL,
 subject TEXT NOT NULL,
 status TEXT NOT NULL,
 audio_drive_file_id TEXT NOT NULL DEFAULT '',
 payload BLOB NOT NULL,
 transcript BLOB,
 result_summary BLOB,
 error_code TEXT,
 created_at REAL NOT NULL,
 updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_video_whisper_bvid_page
 ON video_whisper_tasks(bvid, page, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_video_whisper_status
 ON video_whisper_tasks(status, created_at);
"""

_WHISPER_DIRECT_REPLY_TRIGGER_GROUP = (
    "[系统任务回流触发：刚才在这个群里看到的 B 站无字幕长视频已经通过 Colab Whisper "
    "完成转写与看片总结。请结合 jit_proactive_intent.module_material 里的完整观影笔记，"
    "用自然生动的公开群聊口吻把核心内容和你的主观吐槽分享回群里；"
    "保持公开人设、不要泄露任何私密记忆，这是明确的看片回流结果，不要把 abstain 设为 true]"
)
_WHISPER_DIRECT_REPLY_TRIGGER_OWNER = (
    "[系统任务回流触发：BOISER 刚才在私聊里分享的 B 站无字幕长视频已经通过 Colab Whisper "
    "完成转写与看片总结。请结合 jit_proactive_intent.module_material 里的完整观影笔记，"
    "用自然贴心的私聊口吻直接把核心看点与感想汇报给 BOISER，不要把 abstain 设为 true]"
)


class WhisperJobPayload(BaseModel):
    """Strict payload schema for `whisper_transcribe` Colab compute jobs."""

    model_config = ConfigDict(extra="forbid")

    bvid: str = Field(pattern=r"^BV[1-9A-HJ-NP-Za-km-z]{10}$")
    page: int = Field(default=1, ge=1, le=999)
    audio_file_id: str = Field(min_length=1, max_length=128)
    audio_filename: str = Field(min_length=1, max_length=160)
    audio_sha256: str = Field(min_length=64, max_length=64)
    duration_sec: float = Field(gt=0.0, le=7200.0, allow_inf_nan=False)
    language: Literal["auto", "zh", "en", "ja", "ko"] = "auto"
    model_size: Literal["small", "medium", "large-v3-turbo"] = "large-v3-turbo"

    @field_validator("page", "duration_sec", mode="before")
    @classmethod
    def _reject_bool_numeric(cls, value: Any, info: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError(f"{info.field_name} must be numeric, not bool")
        return value

    @field_validator("audio_file_id")
    @classmethod
    def _check_drive_id(cls, value: str) -> str:
        try:
            return validate_drive_id(value)
        except Rejected:
            raise ValueError("invalid audio_file_id") from None

    @field_validator("audio_filename")
    @classmethod
    def _check_filename(cls, value: str) -> str:
        try:
            return sanitize_drive_filename(value)
        except Rejected:
            raise ValueError("invalid audio_filename") from None

    @field_validator("audio_sha256", mode="before")
    @classmethod
    def _check_sha256(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("audio_sha256 must be a string")
        cleaned = value.strip().lower()
        if not _SHA256_RE.fullmatch(cleaned):
            raise ValueError("invalid audio_sha256")
        return cleaned


def validate_whisper_transcribe_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a `whisper_transcribe` job payload for ColabComputeHub."""
    if not isinstance(payload, dict):
        raise Rejected("colab_invalid_job")
    try:
        parsed = WhisperJobPayload.model_validate(payload)
    except ValidationError:
        raise Rejected("colab_invalid_job") from None
    return parsed.model_dump(mode="json")


def _format_ts(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_whisper_transcript(
    segments: list[dict[str, Any]],
    *,
    max_chars: int = WHISPER_MAX_TRANSCRIPT_CHARS,
) -> str:
    """Format Whisper segment dicts into bounded `[MM:SS-MM:SS] text` lines."""
    if not isinstance(segments, list) or max_chars <= 0:
        return ""
    lines: list[str] = []
    used = 0
    for item in segments[:WHISPER_MAX_SEGMENTS]:
        if not isinstance(item, dict):
            continue
        text = " ".join(clean_text(str(item.get("text") or "")).split()).strip()
        if not text:
            continue
        try:
            start_val = float(item.get("start", 0.0))
            end_val = float(item.get("end", start_val))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start_val) and math.isfinite(end_val)):
            continue
        start_val = max(0.0, start_val)
        end_val = max(start_val, end_val)
        line = f"[{_format_ts(start_val)}-{_format_ts(end_val)}] {text}"
        sep = 1 if lines else 0
        if used + sep + len(line) > max_chars:
            remaining = max_chars - used - sep
            if remaining >= 24:
                lines.append(line[: remaining - 1].rstrip() + "…")
            break
        lines.append(line)
        used += sep + len(line)
    return "\n".join(lines)


def _decode_storyboard_image(storyboard_b64: str) -> ModelImage | None:
    if not isinstance(storyboard_b64, str) or not storyboard_b64.strip():
        return None
    try:
        raw = base64.b64decode(storyboard_b64, validate=True)
    except (ValueError, binascii.Error):
        return None
    if not (1 <= len(raw) <= WHISPER_MAX_STORYBOARD_BYTES):
        return None
    return ModelImage(
        data=base64.b64encode(raw).decode("ascii"),
        mime_type="image/jpeg",
        digest=hashlib.sha256(raw).hexdigest(),
        resolution="high",
    )


def resolve_colab_compute(service: Any) -> Any | None:
    """Resolve optional ColabComputeHub without hard module coupling."""
    if service is None:
        return None
    direct = getattr(service, "colab_compute", None)
    if direct is not None:
        return direct
    modules = getattr(service, "modules", None)
    systems = getattr(modules, "systems", None) if modules is not None else None
    if isinstance(systems, dict):
        colab_mod = systems.get("colab_compute")
        compute = getattr(colab_mod, "compute", None)
        if compute is not None:
            return compute
    return None


def resolve_song_drive(
    service: Any,
    *,
    settings: Any = None,
    store: Any = None,
) -> Any | None:
    """Resolve `SongDriveStore` from `song_studio`, service attribute, or standalone fallback."""
    if service is not None:
        direct = getattr(service, "song_drive", None)
        if direct is not None:
            return direct
        modules = getattr(service, "modules", None)
        systems = getattr(modules, "systems", None) if modules is not None else None
        if isinstance(systems, dict):
            song_mod = systems.get("song_studio")
            drive = getattr(song_mod, "drive", None)
            if drive is not None:
                return drive
            vw_mod = systems.get("video_watch")
            vw_drive = getattr(vw_mod, "song_drive", None)
            if vw_drive is not None:
                return vw_drive
        cached = getattr(service, "_video_whisper_drive", None)
        if cached is not None:
            return cached
        eff_settings = settings if settings is not None else getattr(service, "s", None)
        eff_store = store if store is not None else getattr(service, "store", None)
        if eff_settings is not None and eff_store is not None:
            fallback = SongDriveStore(eff_settings, eff_store)
            with contextlib.suppress(Exception):
                service._video_whisper_drive = fallback
            return fallback
    if settings is not None and store is not None:
        return SongDriveStore(settings, store)
    return None


def whisper_backend_ready(
    service: Any,
    *,
    settings: Any = None,
    store: Any = None,
) -> tuple[bool, Any | None, Any | None]:
    """Return `(ready, compute, drive)` when Colab compute and SongDrive are both available."""
    compute = resolve_colab_compute(service)
    drive = resolve_song_drive(service, settings=settings, store=store)
    if compute is None or drive is None:
        return False, compute, drive
    try:
        compute_cfg_fn = getattr(compute, "configured", None)
        compute_ok = bool(compute_cfg_fn()) if callable(compute_cfg_fn) else False
        compute_enabled = bool(getattr(getattr(compute, "config", None), "enabled", True))
        drive_cfg_fn = getattr(drive, "configured", None)
        drive_ok = bool(drive_cfg_fn()) if callable(drive_cfg_fn) else False
    except Exception:
        return False, compute, drive
    return bool(compute_ok and compute_enabled and drive_ok), compute, drive


def build_whisper_queued_message(
    *,
    bvid: str,
    title: str = "",
    duration: float | None = None,
    page: int = 1,
) -> str:
    """Build an honest, concise user-facing notice when a >15min video enters Whisper queue."""
    clean_t = " ".join(clean_text(title).split()).strip()[:60]
    dur_note = ""
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0:
        mins = max(1, int(round(float(duration) / 60.0)))
        dur_note = f"（约 {mins} 分钟）"
    page_note = f" P{page}" if page > 1 else ""
    label = f"「{clean_t}」({bvid}{page_note})" if clean_t else f"{bvid}{page_note}"
    return (
        f"这个无字幕长视频 {label}{dur_note} 已送去 Colab GPU 跑 Whisper 音频转写啦，"
        "预计几分钟后转写并看完，整理好笔记第一时间回来告诉你喵~"
    )


async def lookup_cached_whisper_transcript(
    store: Any,
    bvid: str,
    page: int,
    *,
    now: float,
    ttl_seconds: float = WHISPER_CACHE_TTL_SECONDS,
) -> dict[str, Any] | None:
    """Return a cached Whisper transcript dict for `(bvid, page)` within the 7-day TTL."""
    if store is None or getattr(store, "db", None) is None:
        return None
    cutoff = now - max(60.0, float(ttl_seconds))
    async with store.lock:
        has_tbl = await store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_whisper_tasks'"
        )
        if not has_tbl:
            return None
        row = await store.one(
            "SELECT id, transcript, updated_at FROM video_whisper_tasks "
            "WHERE bvid=? AND page=? AND status='done' AND transcript IS NOT NULL "
            "AND updated_at>=? ORDER BY updated_at DESC LIMIT 1",
            (bvid, int(page), cutoff),
        )
    if not row or not row["transcript"]:
        return None
    try:
        opened = store.vault.open(f"video-whisper:transcript:{row['id']}", row["transcript"])
    except Exception:
        return None
    if not isinstance(opened, dict):
        return None
    segs = opened.get("segments")
    if not isinstance(segs, list) or not segs:
        return None
    return opened


async def has_active_whisper_task(
    store: Any,
    bvid: str,
    page: int,
    *,
    now: float,
) -> bool:
    """Return True when an active queued Whisper task already exists for `(bvid, page)`."""
    if store is None or getattr(store, "db", None) is None:
        return False
    cutoff = now - WHISPER_ACTIVE_DEDUPE_SECONDS
    async with store.lock:
        has_tbl = await store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_whisper_tasks'"
        )
        if not has_tbl:
            return False
        row = await store.one(
            "SELECT 1 FROM video_whisper_tasks "
            "WHERE bvid=? AND page=? AND status='queued' AND created_at>=? LIMIT 1",
            (bvid, int(page), cutoff),
        )
    return row is not None


async def whisper_status_snapshot(store: Any) -> tuple[int, list[dict[str, Any]]]:
    """Read-only summary of pending count and recent `video_whisper_tasks` rows."""
    if store is None or getattr(store, "db", None) is None:
        return 0, []
    async with store.lock:
        has_tbl = await store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_whisper_tasks'"
        )
        if not has_tbl:
            return 0, []
        pending_row = await store.one(
            "SELECT COUNT(*) FROM video_whisper_tasks WHERE status='queued'"
        )
        rows = await store.all(
            "SELECT id, colab_job_id, bvid, page, lane, status, error_code, created_at, updated_at "
            "FROM video_whisper_tasks ORDER BY created_at DESC LIMIT 10"
        )
    pending = int(pending_row[0] or 0) if pending_row else 0
    return pending, [dict(r) for r in rows]


@dataclass(frozen=True)
class StagedAudioBundle:
    audio_bytes: bytes
    audio_mime: str
    audio_ext: str
    duration_sec: float
    storyboard_b64: str
    source: str


async def _fetch_videoshot_b64(
    watch: Any,
    *,
    bvid: str,
    page: int,
    cid: int | None,
    config: Any,
    cookies: dict[str, str],
    duration: float | None,
) -> str:
    if not watch._cn_delegate_ready():
        return ""
    nt = getattr(watch.svc, "node_transport", None)
    if nt is None:
        return ""
    req_cookies = {k: v for k, v in cookies.items() if v} if isinstance(cookies, dict) else {}
    params: dict[str, Any] = {
        "bvid": bvid,
        "max_seconds": config.max_seconds,
        "cookies": req_cookies,
        "videoshot_only": True,
    }
    if page > 1:
        params["page"] = page
    if cid is not None:
        params["cid"] = cid
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0:
        params["duration"] = float(duration)
    try:
        sb = await nt.call("bili.video_storyboard", params, timeout=60.0)
    except asyncio.CancelledError:
        raise
    except Exception:
        return ""
    if not isinstance(sb, dict) or sb.get("mime_type") != "image/jpeg":
        return ""
    data_b64 = sb.get("data_b64")
    if not isinstance(data_b64, str) or not data_b64:
        return ""
    if _decode_storyboard_image(data_b64) is None:
        return ""
    return data_b64


async def _fetch_audio_via_nas(
    watch: Any,
    *,
    bvid: str,
    page: int,
    cid: int | None,
    config: Any,
    cookies: dict[str, str],
    valid: Any,
) -> StagedAudioBundle | None:
    if not (config.prefer_nas_media and watch._nas_media_ready()):
        return None
    nt = watch.svc.node_transport
    req_cookies = {k: v for k, v in cookies.items() if v} if isinstance(cookies, dict) else {}
    fetch_params: dict[str, Any] = {
        "bvid": bvid,
        "page": page,
        "mode": "audio_keyframes",
        "max_seconds": config.max_seconds,
        "max_audio_seconds": config.whisper_max_seconds,
        "max_video_bytes": 40 * 1024 * 1024,
        "max_audio_bytes": WHISPER_MAX_AUDIO_BYTES,
        "cookies": req_cookies,
    }
    if cid is not None:
        fetch_params["cid"] = cid

    media_id: str | None = None
    released = False

    async def release_remote() -> None:
        nonlocal released
        if media_id and not released:
            released = True

            async def _do_release() -> None:
                with contextlib.suppress(Exception):
                    await nt.call("bili.media_release", {"media_id": media_id}, timeout=10.0)

            await asyncio.shield(_do_release())

    try:
        await valid()
        meta = await nt.call("bili.video_fetch", fetch_params, timeout=180.0)
        if isinstance(meta, dict):
            raw_id = meta.get("media_id")
            if isinstance(raw_id, str) and raw_id:
                media_id = raw_id
        await valid()
        if not isinstance(meta, dict) or not media_id or not _MEDIA_ID_RE.fullmatch(media_id):
            return None
        if meta.get("mode") != "audio_keyframes":
            return None

        raw_dur = meta.get("duration")
        if (
            isinstance(raw_dur, bool)
            or not isinstance(raw_dur, (int, float))
            or not math.isfinite(raw_dur)
            or raw_dur <= 0
            or raw_dur > config.whisper_max_seconds
        ):
            return None
        media_duration = float(raw_dur)

        byte_size = meta.get("byte_size")
        if (
            isinstance(byte_size, bool)
            or not isinstance(byte_size, int)
            or not 1 <= byte_size <= WHISPER_MAX_AUDIO_BYTES
        ):
            return None

        expected_sha = meta.get("sha256")
        if not isinstance(expected_sha, str) or not _SHA256_RE.fullmatch(expected_sha.lower()):
            return None
        expected_sha = expected_sha.lower()

        mime_type = str(meta.get("mime_type") or "audio/mpeg").split(";")[0].strip().lower()
        audio_ext = _MIME_TO_EXT.get(mime_type, ".mp3")

        total_chunks = meta.get("total_chunks")
        chunk_size = meta.get("chunk_size")
        if (
            isinstance(total_chunks, bool)
            or not isinstance(total_chunks, int)
            or not 1 <= total_chunks <= WHISPER_MAX_NAS_CHUNKS
            or isinstance(chunk_size, bool)
            or not isinstance(chunk_size, int)
            or not 1 <= chunk_size <= 768_000
        ):
            return None

        hasher = hashlib.sha256()
        audio_buf = bytearray()
        for seq in range(total_chunks):
            await valid()
            chunk = await nt.call(
                "bili.media_chunk",
                {"media_id": media_id, "seq": seq},
                timeout=30.0,
            )
            if not isinstance(chunk, dict) or chunk.get("seq") != seq:
                return None
            data_b64 = chunk.get("data_b64")
            if not isinstance(data_b64, str) or not data_b64:
                return None
            raw_chunk = base64.b64decode(data_b64, validate=True)
            if len(audio_buf) + len(raw_chunk) > byte_size:
                return None
            hasher.update(raw_chunk)
            audio_buf.extend(raw_chunk)

        if len(audio_buf) != byte_size or hasher.hexdigest() != expected_sha:
            return None

        await release_remote()
        await valid()

        sb_b64 = meta.get("storyboard_b64")
        valid_sb = (
            sb_b64
            if isinstance(sb_b64, str) and _decode_storyboard_image(sb_b64) is not None
            else ""
        )
        return StagedAudioBundle(
            audio_bytes=bytes(audio_buf),
            audio_mime="audio/mpeg" if audio_ext == ".mp3" else mime_type,
            audio_ext=audio_ext,
            duration_sec=media_duration,
            storyboard_b64=valid_sb,
            source="nas_audio_keyframes",
        )
    except asyncio.CancelledError:
        raise
    except Rejected as exc:
        code = str(exc)
        if code in {"video_download_risk", "bili_account_risk"}:
            raise Rejected("video_download_risk") from None
        if code in {"video_download_cookie_expired", "bili_cookie_expired"}:
            raise Rejected("video_download_cookie_expired") from None
        if code in {"video_watch_invalidated", "budget_hard_stop"}:
            raise
        return None
    except (TimeoutError, ValueError, binascii.Error, OSError):
        return None
    finally:
        await release_remote()


async def _fetch_audio_via_song_finder(
    watch: Any,
    *,
    bvid: str,
    page: int,
    cid: int | None,
    config: Any,
    cookies: dict[str, str],
    duration: float | None,
    valid: Any,
) -> StagedAudioBundle | None:
    """Fallback: anonymous no-cookie `song_finder.fetch_source` + best-effort `videoshot`."""
    bus = getattr(watch.svc, "plugin_bus", None)
    if bus is None or not song_finder_online(bus):
        return None
    invoke_tool = getattr(bus, "invoke_tool", None)
    if not callable(invoke_tool):
        return None
    await valid()
    sb_b64 = await _fetch_videoshot_b64(
        watch,
        bvid=bvid,
        page=page,
        cid=cid,
        config=config,
        cookies=cookies,
        duration=duration,
    )
    await valid()
    try:
        res = await invoke_tool(
            SONG_FINDER_PLUGIN_ID,
            SONG_FINDER_FETCH_ACTION,
            {
                "candidate_id": f"bilibili_public:{bvid}",
                "strategy": "bilibili_public",
                "output_format": "mp3",
                "max_duration_sec": min(int(config.whisper_max_seconds), 900),
            },
            max_request_blob_bytes=0,
            max_response_blob_bytes=WHISPER_MAX_AUDIO_BYTES,
            timeout=180.0,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        return None
    await valid()
    raw_blob = getattr(res, "blob", None)
    if not isinstance(raw_blob, (bytes, bytearray)) or not (
        1 <= len(raw_blob) <= WHISPER_MAX_AUDIO_BYTES
    ):
        return None
    res_data = res.data if isinstance(getattr(res, "data", None), dict) else {}
    raw_mime = str(getattr(res, "blob_mime_type", "") or res_data.get("mime_type") or "audio/mpeg")
    clean_mime = raw_mime.split(";")[0].strip().lower() or "audio/mpeg"
    ext = _MIME_TO_EXT.get(clean_mime, ".mp3")
    raw_fname = str(getattr(res, "blob_filename", "") or "")
    if raw_fname:
        cand_ext = Path(raw_fname).suffix.lower()
        if cand_ext in {".mp3", ".m4a", ".ogg", ".opus", ".wav", ".flac"}:
            ext = cand_ext
    raw_dur = res_data.get("duration_sec")
    eff_dur = (
        float(raw_dur)
        if isinstance(raw_dur, (int, float))
        and not isinstance(raw_dur, bool)
        and math.isfinite(raw_dur)
        and raw_dur > 0
        else float(duration or config.whisper_min_seconds)
    )
    return StagedAudioBundle(
        audio_bytes=bytes(raw_blob),
        audio_mime=clean_mime,
        audio_ext=ext,
        duration_sec=min(eff_dur, float(config.whisper_max_seconds)),
        storyboard_b64=sb_b64,
        source="song_finder",
    )


async def fetch_long_video_audio_and_storyboard(
    watch: Any,
    *,
    bvid: str,
    page: int,
    cid: int | None,
    config: Any,
    cookies: dict[str, str],
    duration: float | None,
    valid: Any,
) -> StagedAudioBundle | None:
    """Fetch long-video audio + optional 3x3 videoshot via CN NAS primary or song_finder."""
    bundle = await _fetch_audio_via_nas(
        watch,
        bvid=bvid,
        page=page,
        cid=cid,
        config=config,
        cookies=cookies,
        valid=valid,
    )
    if bundle is not None:
        return bundle
    return await _fetch_audio_via_song_finder(
        watch,
        bvid=bvid,
        page=page,
        cid=cid,
        config=config,
        cookies=cookies,
        duration=duration,
        valid=valid,
    )


async def _synthesize_from_whisper_transcript(
    watch: Any,
    *,
    bvid: str,
    material: dict[str, Any],
    transcript_doc: dict[str, Any],
    storyboard_b64: str,
    subject: str,
    lane: str,
    deep: bool,
    query: str = "",
    message: Any = None,
    before_call: Any = None,
) -> str:
    segments = transcript_doc.get("segments") if isinstance(transcript_doc, dict) else []
    transcript_text = format_whisper_transcript(segments if isinstance(segments, list) else [])
    if not transcript_text:
        raise Rejected("whisper_transcript_empty")

    enriched = dict(material)
    enriched["subtitle_excerpt"] = transcript_text
    enriched["subtitle_complete"] = not bool(transcript_doc.get("truncated", False))
    enriched["subtitle_status"] = "whisper_transcript"
    enriched["material_scope"] = "whisper_transcript"
    gen_payload = watch.bounded(enriched, query, patrol=(lane == "patrol"))
    gen_payload["analysis_mode"] = "whisper_keyframes"
    gen_payload["material_scope"] = "whisper_transcript"
    gen_payload["storyboard_note"] = WHISPER_NOTE

    storyboard_img = _decode_storyboard_image(storyboard_b64)
    screen_images = [storyboard_img.gate()] if storyboard_img is not None else None
    gen_images = [storyboard_img] if storyboard_img is not None else None

    await watch.svc.ai.screen(
        gen_payload,
        subject,
        purpose="source",
        budget_lane=lane,
        images=screen_images,
        before_call=before_call,
    )
    return await watch.svc.ai.generate(
        gen_payload,
        subject,
        summary=True,
        deep=deep,
        budget_lane=lane,
        message=message,
        images=gen_images,
        before_call=before_call,
    )


async def try_handle_long_video_whisper(
    watch: Any,
    *,
    bvid: str,
    payload: dict[str, Any],
    subject: str,
    lane: str,
    message: Any,
    deep: bool,
    config: Any,
    cookies: dict[str, str],
    key: str,
    valid: Any,
    page: int = 1,
    cid: int | None = None,
) -> tuple[Any | None, str | None]:
    """Handle >15 min no-subtitle videos via 7-day Whisper cache or non-blocking Colab queue.

    Returns `(VideoAnalysis, reason_for_attempt)` when handled, or `(None, None)` to allow
    existing NAS audio / CN storyboard fallbacks to proceed untouched.
    """
    from .video_watch import VideoAnalysis

    if not config.colab_whisper_enabled:
        return None, None
    if str(payload.get("subtitle_excerpt") or "").strip():
        return None, None

    raw_dur = payload.get("duration")
    if (
        isinstance(raw_dur, bool)
        or not isinstance(raw_dur, (int, float))
        or not math.isfinite(raw_dur)
        or raw_dur <= 0
    ):
        return None, None
    duration = float(raw_dur)
    if duration < config.whisper_min_seconds or duration > config.whisper_max_seconds:
        return None, None

    now = watch.clock()
    # 1. Fast path: 7-day cached transcript hit -> synchronous Gemini deep reading.
    cached = await lookup_cached_whisper_transcript(watch.store, bvid, page, now=now)
    if cached is not None:
        await valid()
        sb_b64 = await _fetch_videoshot_b64(
            watch,
            bvid=bvid,
            page=page,
            cid=cid,
            config=config,
            cookies=cookies,
            duration=duration,
        )
        await valid()
        async with watch.store.transaction():
            await watch.store.db.execute(
                "UPDATE video_watch_attempts SET duration=?,bytes=? WHERE id=?",
                (duration, len(sb_b64), key),
            )
        query = str(payload.get("current_message") or "")
        result_text = await _synthesize_from_whisper_transcript(
            watch,
            bvid=bvid,
            material=payload,
            transcript_doc=cached,
            storyboard_b64=sb_b64,
            subject=subject,
            lane=lane,
            deep=deep,
            query=query,
            message=message,
            before_call=valid,
        )
        await valid(check_budget=False)
        return (
            VideoAnalysis(result_text, "whisper_transcript", "whisper_keyframes", None),
            None,
        )

    # 2. Check Colab compute + SongDrive availability before touching media transport.
    ready, compute, drive = whisper_backend_ready(watch.svc, settings=watch.s, store=watch.store)
    if not ready or compute is None or drive is None:
        return None, None

    title = str(payload.get("title") or "")
    # 3. Avoid duplicate active GPU jobs for the exact same (bvid, page).
    if await has_active_whisper_task(watch.store, bvid, page, now=now):
        notice_text = build_whisper_queued_message(
            bvid=bvid, title=title, duration=duration, page=page
        )
        return (
            VideoAnalysis(notice_text, "whisper_pending", "whisper_queued", "whisper_queued"),
            "whisper_queued",
        )

    # 4. Fetch audio + optional 3x3 videoshot JPEG inside hakimi-bot / CN NAS.
    bundle = await fetch_long_video_audio_and_storyboard(
        watch,
        bvid=bvid,
        page=page,
        cid=cid,
        config=config,
        cookies=cookies,
        duration=duration,
        valid=valid,
    )
    if bundle is None:
        return None, None

    await valid()
    task_id = uuid.uuid4().hex
    cache_filename = f"whisper_{task_id}{bundle.audio_ext}"
    audio_sha256 = hashlib.sha256(bundle.audio_bytes).hexdigest()

    try:
        uploaded = await drive.upload_cache_bytes(
            cache_filename,
            bundle.audio_bytes,
            mime_type=bundle.audio_mime,
            app_properties={"kind": "whisper_audio", "bvid": bvid, "task_id": task_id},
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning(
            "event=video_whisper_stage_failed bvid=%s reason=%s",
            bvid,
            type(exc).__name__,
        )
        return None, None

    audio_file_id = str(uploaded.get("file_id") or "")
    if not audio_file_id:
        return None, None

    reply_scope = (
        watch.store.session_scope(message)
        if message is not None and hasattr(watch.store, "session_scope")
        else ""
    )
    is_owner_private = bool(
        message is not None and message.kind == "private" and is_persona_owner(message, watch.s)
    )
    sealed_payload = watch.store.vault.seal(
        f"video-whisper:payload:{task_id}",
        {
            "bvid": bvid,
            "page": page,
            "title": title,
            "material": payload,
            "query": str(payload.get("current_message") or ""),
            "storyboard_b64": bundle.storyboard_b64,
            "reply_scope": reply_scope,
            "is_owner_private": is_owner_private,
            "deep": bool(deep),
            "duration": bundle.duration_sec,
            "source": bundle.source,
        },
    )
    ts = watch.clock()
    async with watch.store.transaction():
        await watch.store.db.execute(
            "INSERT INTO video_whisper_tasks ("
            "id, colab_job_id, bvid, page, lane, subject, status, audio_drive_file_id, "
            "payload, transcript, result_summary, error_code, created_at, updated_at"
            ") VALUES (?,NULL,?,?,?,?,'queued',?,?,NULL,NULL,NULL,?,?)",
            (
                task_id,
                bvid,
                page,
                lane,
                subject,
                audio_file_id,
                sealed_payload,
                ts,
                ts,
            ),
        )
        await watch.store.db.execute(
            "UPDATE video_watch_attempts SET duration=?,bytes=? WHERE id=?",
            (bundle.duration_sec, len(bundle.audio_bytes), key),
        )

    job_payload = {
        "bvid": bvid,
        "page": page,
        "audio_file_id": audio_file_id,
        "audio_filename": cache_filename,
        "audio_sha256": audio_sha256,
        "duration_sec": round(bundle.duration_sec, 2),
        "language": "auto",
        "model_size": config.whisper_model,
    }
    try:
        submitted = await compute.submit_job(
            WHISPER_JOB_TYPE,
            job_payload,
            requester="video_watch",
        )
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await drive.delete_cache_file(audio_file_id)
        raise
    except Exception as exc:
        err_code = str(exc) if isinstance(exc, Rejected) else type(exc).__name__
        with contextlib.suppress(Exception):
            await drive.delete_cache_file(audio_file_id)
        async with watch.store.transaction():
            await watch.store.db.execute(
                "UPDATE video_whisper_tasks SET status='failed', error_code=?, updated_at=? "
                "WHERE id=?",
                (err_code[:48], watch.clock(), task_id),
            )
        log.warning("event=video_whisper_submit_failed bvid=%s reason=%s", bvid, err_code[:48])
        return None, None

    colab_job_id = str(submitted.get("id") or "")
    async with watch.store.transaction():
        await watch.store.db.execute(
            "UPDATE video_whisper_tasks SET colab_job_id=?, updated_at=? WHERE id=?",
            (colab_job_id or None, watch.clock(), task_id),
        )

    notice_text = build_whisper_queued_message(
        bvid=bvid, title=title, duration=bundle.duration_sec, page=page
    )
    return (
        VideoAnalysis(notice_text, "whisper_pending", "whisper_queued", "whisper_queued"),
        "whisper_queued",
    )


async def prepare_whisper_dispatch(
    drive: Any,
    job: dict[str, Any],
) -> dict[str, Any]:
    """Build transient, least-privilege Drive dispatch context (`cache/` folder only)."""
    if drive is None or not drive.configured():
        raise Rejected("song_drive_not_configured")
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    audio_file_id = str(payload.get("audio_file_id") or "").strip()
    audio_filename = str(payload.get("audio_filename") or "").strip()
    audio_sha256 = str(payload.get("audio_sha256") or "").strip().lower()
    if not audio_file_id or not audio_sha256:
        raise Rejected("colab_invalid_job")

    cache_folder_id = await drive.ensure_cache_folder()
    verify_fn = getattr(drive, "_verify_file_in_role", None)
    if callable(verify_fn):
        await verify_fn(audio_file_id, "cache")
    token_info = await drive.get_short_lived_token(min_ttl_seconds=1800)
    access_token = str(token_info.get("access_token") or "").strip()
    if not access_token:
        raise Rejected("song_drive_token_failed")

    return {
        "drive": {
            "access_token": access_token,
            "folders": {"cache": cache_folder_id},
            "files": {
                "whisper_audio_file_id": audio_file_id,
                "whisper_audio_name": audio_filename,
                "whisper_audio_sha256": audio_sha256,
            },
        }
    }


async def _deliver_whisper_chat_backflow(
    watch: Any,
    *,
    task_id: str,
    bvid: str,
    page: int,
    title: str,
    reply_scope: str,
    is_owner_private: bool,
    summary: str,
) -> None:
    svc = watch.svc
    now = watch.clock()
    dedupe_key = f"video_watch:whisper:{bvid}:p{page}:{task_id[:8]}"
    visibility: Literal["public", "owner_private"] = (
        "owner_private" if is_owner_private else "public"
    )
    clean_title = sanitize_sensor_text(title or bvid, watch.s, max_tokens=24)[:64]
    clean_summary = sanitize_sensor_text(summary, watch.s, max_tokens=600)

    ledger = getattr(svc, "event_ledger", None)
    if ledger is not None and hasattr(ledger, "post"):
        with contextlib.suppress(Exception):
            await ledger.post(
                "video_watch",
                "video_whisper_ready",
                f"长视频 {clean_title}（{bvid}）Whisper 转写看片已完成：{clean_summary[:180]}",
                payload={
                    "bvid": bvid,
                    "page": page,
                    "title": clean_title,
                    "summary": clean_summary[:800],
                    "reply_scope": reply_scope,
                },
                dedupe_key=dedupe_key,
                visibility=visibility,
                now=now,
            )

    if not reply_scope:
        return

    delivery_id = f"whisper_reply_{uuid.uuid4().hex[:10]}"
    target_msg = resolve_social_message(
        svc,
        reply_scope,
        event_id=f"video_whisper:{delivery_id}",
        created_at=now,
    )
    if target_msg is None or not authorize(target_msg, watch.s):
        return

    modules = getattr(svc, "modules", None)
    chat_platforms = getattr(modules, "chat_platforms", None) if modules is not None else None
    if isinstance(chat_platforms, dict):
        mod = chat_platforms.get(target_msg.platform)
        if mod is not None and (
            getattr(mod, "inactive_reason", None) is not None
            or not mod.chat_connected(target_msg.platform)
        ):
            return

    private_owner = target_msg.kind == "private" and is_persona_owner(target_msg, watch.s)
    ticket: dict[str, Any] = {
        "id": delivery_id,
        "action_name": "social.speak",
        "target_module": "video_watch",
        "action_type": "video_whisper_direct_reply",
        "target_scope": reply_scope,
        "origin": "owner_chat" if private_owner else "group_chat",
        "direct_reply": True,
        "material_max_tokens": 900,
        "trigger_message": (
            _WHISPER_DIRECT_REPLY_TRIGGER_OWNER
            if private_owner
            else _WHISPER_DIRECT_REPLY_TRIGGER_GROUP
        ),
        "intent_note": {
            "note": (
                f"长视频「{clean_title}」({bvid}) 已完成 Whisper 转写看片，请把观影笔记发回当前会话"
            )
        },
        "gate_condition": {},
    }
    call = ActionCall(
        ticket=ticket,
        args=NoArgs(),
        now=now,
        evidence={
            "event_type": "video_whisper_ready",
            "source_module": "video_watch",
            "payload": {
                "bvid": bvid,
                "page": page,
                "title": clean_title,
                "mode": "whisper_keyframes",
                "summary": clean_summary,
            },
        },
        still_allowed=lambda: bool(authorize(target_msg, watch.s)),
    )
    try:
        outcome = await speak_proactive(svc, target_msg, call)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning(
            "event=video_whisper_backflow_failed bvid=%s reason=%s",
            bvid,
            type(exc).__name__,
        )
        return

    if (
        getattr(outcome, "status", "") == "done"
        and ledger is not None
        and hasattr(ledger, "consume")
    ):
        with contextlib.suppress(Exception):
            await ledger.consume(
                dedupe_key,
                consumer="video_watch",
                allow_owner_private=is_owner_private,
                allowed_sources={"video_watch"},
                now=watch.clock(),
            )


async def _deliver_whisper_patrol_backflow(
    watch: Any,
    *,
    bvid: str,
    title: str,
    summary: str,
    duration_sec: float,
) -> None:
    svc = watch.svc
    store = watch.store
    secrets = getattr(svc, "secrets", None) or configured_secrets(watch.s)
    public_summary = redact_public_summary(safe_output(summary, secrets, limit=1000))
    labeled_text = f"公开长片转写学习 · {bvid}\n{public_summary}"
    now = watch.clock()

    async with store.transaction():
        has_hist = await store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bili_watched_history'"
        )
        if has_hist:
            existing = await store.one(
                "SELECT run_id FROM bili_watched_history WHERE bvid=?", (bvid,)
            )
            sealed = store.vault.seal("bili-learn:" + bvid, labeled_text)
            if existing:
                await store.db.execute(
                    "UPDATE bili_watched_history SET status='done', summary=? WHERE bvid=?",
                    (sealed, bvid),
                )
            else:
                await store.db.execute(
                    "INSERT INTO bili_watched_history (bvid, run_id, status, created, summary) "
                    "VALUES (?, ?, 'done', ?, ?)",
                    (bvid, f"whisper-{uuid.uuid4().hex[:8]}", now, sealed),
                )

    ws_mgr = getattr(svc, "world_state", None)
    if ws_mgr is not None and hasattr(ws_mgr, "publish_event"):
        event_payload = build_watched_event_payload(
            bvid=bvid,
            learning_seconds=max(1.0, float(duration_sec or 1.0)),
            private_first=False,
            owner_private=False,
            audience="",
            title=str(title or ""),
            summary=public_summary,
        )
        with contextlib.suppress(Exception):
            await ws_mgr.publish_event(
                "bilibili_surf",
                "bili_video_watched",
                event_payload,
                importance="normal",
                business_key=f"{bvid}:whisper",
            )


async def _notify_whisper_failure(watch: Any, *, bvid: str, title: str, error_code: str) -> None:
    proactive = getattr(watch.svc, "proactive", None)
    if proactive is None:
        return
    alert_fn = getattr(proactive, "alert", None)
    if not callable(alert_fn):
        return
    clean_t = " ".join(clean_text(title).split()).strip()[:48] or bvid
    with contextlib.suppress(Exception):
        await alert_fn(
            f"video_whisper_failed_{bvid}",
            f"BOISER，长视频「{clean_t}」（{bvid}）的 Colab Whisper 转写任务失败了"
            f"（{error_code}），临时音频已自动清理喵。",
        )


async def on_whisper_job_completed(
    watch: Any,
    drive: Any,
    job: dict[str, Any],
) -> None:
    """Handle completion of a `whisper_transcribe` Colab job with guaranteed cache cleanup."""
    job_id = str(job.get("id") or "").strip()
    job_payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    fallback_file_id = str(job_payload.get("audio_file_id") or "").strip()

    row = None
    if job_id and watch.store is not None and getattr(watch.store, "db", None) is not None:
        async with watch.store.lock:
            has_tbl = await watch.store.one(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_whisper_tasks'"
            )
            if has_tbl:
                row = await watch.store.one(
                    "SELECT * FROM video_whisper_tasks WHERE colab_job_id=?", (job_id,)
                )

    audio_drive_file_id = (
        str(row["audio_drive_file_id"] or "").strip() if row is not None else fallback_file_id
    ) or fallback_file_id

    try:
        if row is None:
            return
        task_id = str(row["id"])
        bvid = str(row["bvid"])
        page = int(row["page"] or 1)
        lane = str(row["lane"] or "chat")
        subject = str(row["subject"] or "")
        status = str(job.get("status") or "failed").lower()

        try:
            task_meta = watch.store.vault.open(f"video-whisper:payload:{task_id}", row["payload"])
        except Exception:
            task_meta = {}
        if not isinstance(task_meta, dict):
            task_meta = {}
        title = str(task_meta.get("title") or "")
        material = task_meta.get("material") if isinstance(task_meta.get("material"), dict) else {}
        storyboard_b64 = str(task_meta.get("storyboard_b64") or "")
        reply_scope = str(task_meta.get("reply_scope") or "")
        is_owner_private = bool(task_meta.get("is_owner_private", False))
        deep = bool(task_meta.get("deep", False))
        query = str(task_meta.get("query") or "")

        if status != "succeeded":
            err_code = str(job.get("error_code") or status or "whisper_failed")[:48]
            async with watch.store.transaction():
                await watch.store.db.execute(
                    "UPDATE video_whisper_tasks SET status='failed', error_code=?, updated_at=? "
                    "WHERE id=?",
                    (err_code, watch.clock(), task_id),
                )
            if lane == "chat":
                await _notify_whisper_failure(watch, bvid=bvid, title=title, error_code=err_code)
            return

        result_obj = job.get("result") if isinstance(job.get("result"), dict) else {}
        raw_segs = result_obj.get("segments")
        segments = raw_segs if isinstance(raw_segs, list) else []
        if not segments:
            async with watch.store.transaction():
                await watch.store.db.execute(
                    "UPDATE video_whisper_tasks SET status='failed', error_code=?, updated_at=? "
                    "WHERE id=?",
                    ("whisper_empty_transcript", watch.clock(), task_id),
                )
            if lane == "chat":
                await _notify_whisper_failure(
                    watch, bvid=bvid, title=title, error_code="whisper_empty_transcript"
                )
            return

        transcript_doc = {
            "bvid": bvid,
            "page": page,
            "language": str(result_obj.get("language") or "unknown")[:16],
            "language_probability": float(result_obj.get("language_probability") or 0.0),
            "duration_sec": float(result_obj.get("duration_sec") or task_meta.get("duration") or 0),
            "model_size": str(result_obj.get("model_size") or "")[:32],
            "device": str(result_obj.get("device") or "")[:16],
            "segment_count": len(segments),
            "truncated": bool(result_obj.get("truncated", False)),
            "segments": segments[:WHISPER_MAX_SEGMENTS],
        }

        try:
            raw_summary = await _synthesize_from_whisper_transcript(
                watch,
                bvid=bvid,
                material=material or {"bvid": bvid, "title": title},
                transcript_doc=transcript_doc,
                storyboard_b64=storyboard_b64,
                subject=subject,
                lane=lane,
                deep=deep,
                query=query,
            )
            secrets = getattr(watch.svc, "secrets", None) or configured_secrets(watch.s)
            clean_summary = safe_output(str(raw_summary or "").strip(), secrets, limit=1500)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_code = (
                str(exc)
                if isinstance(exc, Rejected) and _SAFE_CODE_RE.fullmatch(str(exc))
                else type(exc).__name__
            )[:48]
            async with watch.store.transaction():
                await watch.store.db.execute(
                    "UPDATE video_whisper_tasks SET status='failed', error_code=?, updated_at=? "
                    "WHERE id=?",
                    (err_code, watch.clock(), task_id),
                )
            if lane == "chat":
                await _notify_whisper_failure(watch, bvid=bvid, title=title, error_code=err_code)
            return

        sealed_tx = watch.store.vault.seal(f"video-whisper:transcript:{task_id}", transcript_doc)
        sealed_sum = watch.store.vault.seal(f"video-whisper:summary:{task_id}", clean_summary)
        async with watch.store.transaction():
            await watch.store.db.execute(
                "UPDATE video_whisper_tasks SET status='done', transcript=?, result_summary=?, "
                "error_code=NULL, updated_at=? WHERE id=?",
                (sealed_tx, sealed_sum, watch.clock(), task_id),
            )

        if lane == "chat":
            await _deliver_whisper_chat_backflow(
                watch,
                task_id=task_id,
                bvid=bvid,
                page=page,
                title=title,
                reply_scope=reply_scope,
                is_owner_private=is_owner_private,
                summary=clean_summary,
            )
        elif lane == "patrol":
            await _deliver_whisper_patrol_backflow(
                watch,
                bvid=bvid,
                title=title,
                summary=clean_summary,
                duration_sec=transcript_doc["duration_sec"],
            )
    finally:
        if audio_drive_file_id and drive is not None:
            del_fn = getattr(drive, "delete_cache_file", None)
            if callable(del_fn):
                try:
                    await del_fn(audio_drive_file_id)
                except Exception as exc:
                    log.warning(
                        "event=video_whisper_cache_cleanup_failed reason=%s",
                        type(exc).__name__,
                    )
