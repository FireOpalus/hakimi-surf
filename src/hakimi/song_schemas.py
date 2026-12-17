"""Constants, SQLite schema, validators, and Pydantic payloads for the songbook."""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .security import Rejected, clean_text

MAX_SONG_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_LEARN_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_REF_VOICE_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_STORED_SONG_BYTES = 1_800_000
MAX_SONG_DURATION_SECONDS = 58.0
MIN_SONG_DURATION_MS = 1000
MAX_SONGS = 300
MAX_SONG_TAKES = 8
MAX_REVIEW_NOTE_LEN = 300
MAX_SONG_LIBRARY_BYTES = 500 * 1024 * 1024
MAX_PROMPT_SONGS = 40
DEFAULT_SONG_CACHE_MAX_BYTES = 30 * 1024 * 1024
DEFAULT_FULL_SONG_CACHE_MAX_BYTES = 64 * 1024 * 1024
MAX_SONG_SECTIONS = 16
MAX_SECTION_NAME_CHARS = 24
MAX_FULL_SONG_BYTES = 25 * 1024 * 1024
MAX_FULL_SONG_DURATION_MS = 900_000
MAX_SLICE_DURATION_SECONDS = 56.0
MAX_FULL_SLICE_DURATION_SECONDS = 180.0
MIN_SECTION_SPAN_SECONDS = 3.0
CACHE_EVICT_INTERVAL_SECONDS = 1800.0
LAST_USED_PERSIST_INTERVAL_SECONDS = 300.0
DRIVE_PROBE_CACHE_TTL_SECONDS = 45.0
_INBOX_STREAM_THRESHOLD_BYTES = 4 * 1024 * 1024
_INBOX_STREAM_CHUNK_BYTES = 2 * 1024 * 1024
_TAKE_PREVIEW_CACHE_MAX_ITEMS = 8
_TAKE_PREVIEW_CACHE_MAX_BYTES = 16 * 1024 * 1024

MIN_SONG_PITCH = -24
MAX_SONG_PITCH = 24
CoverEngine = Literal["dual", "yingmusic_svc", "seed_vc", "rvc"]
DEFAULT_COVER_ENGINE: CoverEngine = "dual"
AVAILABLE_COVER_ENGINES: tuple[str, ...] = ("dual", "yingmusic_svc", "seed_vc", "rvc")
SINGLE_COVER_ENGINES: tuple[str, ...] = ("yingmusic_svc", "seed_vc", "rvc")
AUDITION_STATUSES: frozenset[str] = frozenset(
    {"picked", "fallback_single", "fallback_error", "manual", "none"}
)
RVC_DEFAULT_INDEX_RATE = 0.15
RVC_DEFAULT_PROTECT = 0.42
RVC_DEFAULT_VOLUME_ENVELOPE = 0.25
DEFAULT_BACKING_GAIN_DB = -14.0
MIN_BACKING_GAIN_DB = -24.0
MAX_BACKING_GAIN_DB = -6.0
RVC_DEFAULT_SKIP_BACKING = True
RVC_DEFAULT_SKIP_DEREVERB = False
RVC_DEFAULT_PARAMS: dict[str, Any] = {
    "model_name": "hakimi",
    "index_rate": RVC_DEFAULT_INDEX_RATE,
    "protect": RVC_DEFAULT_PROTECT,
    "volume_envelope": RVC_DEFAULT_VOLUME_ENVELOPE,
    "backing_gain_db": DEFAULT_BACKING_GAIN_DB,
    "skip_backing": RVC_DEFAULT_SKIP_BACKING,
    "skip_dereverb": RVC_DEFAULT_SKIP_DEREVERB,
    "f0_method": "rmvpe",
}
RVC_COVER_DEFAULT_GPU = "L4"
RVC_COVER_FALLBACK_GPUS: tuple[str, ...] = ("A100", "G4", "H100", "T4")
RVC_COVER_ALLOWED_GPUS: tuple[str, ...] = ("L4", "A100", "G4", "H100", "T4")
RVC_COVER_TIMEOUT_SECONDS = 3000
RVC_TRAIN_DEFAULT_GPU = "H100"
RVC_TRAIN_FALLBACK_GPUS: tuple[str, ...] = ("A100",)
RVC_TRAIN_ALLOWED_GPUS: tuple[str, ...] = ("H100", "A100")
RVC_TRAIN_TIMEOUT_SECONDS = 3600
SONG_FINDER_PLUGIN_ID = "song_finder"
SONG_FINDER_SEARCH_ACTION = "song_finder.search"
SONG_FINDER_FETCH_ACTION = "song_finder.fetch_source"
SONG_FINDER_SEARCH_TIMEOUT_SECONDS = 75.0
SONG_FINDER_VALID_STRATEGIES: frozenset[str] = frozenset({"auto", "bilibili_public", "youtube"})
_SONG_FINDER_CANDIDATE_ID_RE = re.compile(r"^(youtube|bilibili_public):[A-Za-z0-9_-]{4,32}\Z")
_SONG_SOURCE_MAX_LEN = 240
_BVID_PATTERN = r"BV[1-9A-HJ-NP-Za-km-z]{10}"
_YT_ID_PATTERN = r"[A-Za-z0-9_-]{11}"
_EXACT_SONG_CANDIDATE_RE = re.compile(
    rf"^(?:bilibili_public:{_BVID_PATTERN}|youtube:{_YT_ID_PATTERN})\Z"
)
_BARE_BVID_RE = re.compile(rf"^({_BVID_PATTERN})\Z")
_YOUTUBE_ID_RE = re.compile(rf"^{_YT_ID_PATTERN}\Z")
_BILI_VIDEO_PATH_RE = re.compile(rf"^/video/({_BVID_PATTERN})(?:/[^\s]*)?\Z")
_YOUTU_BE_PATH_RE = re.compile(rf"^/({_YT_ID_PATTERN})/?\Z")
_BILI_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
)
_YT_WATCH_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
)
SONG_FINDER_MAX_AUDIO_BYTES = 40 * 1024 * 1024
SONG_FINDER_TIMEOUT_SECONDS = 240.0
_SONG_FINDER_UNAVAILABLE_ERRORS = frozenset(
    {
        "plugin_offline",
        "plugin_disabled",
        "plugin_disconnected",
        "plugin_rpc_timeout",
        "action_not_found",
        "plugin_scope_rejected",
        "plugin_blob_disabled",
        "plugin_blob_backpressure",
    }
)

MAX_SONG_TITLE_LEN = 60
ALLOWED_SONG_TITLE_PUNCT = frozenset(
    " _-'’‘&!?！？,，.。、~～+:：·・—–()（）[]【】「」『』@#%*=♡♥★☆♪♫"
)
SONG_ID_RE = re.compile(r"^[a-f0-9]{32}\Z")
TAKE_KEY_RE = re.compile(r"^[a-z0-9_-]{1,32}\Z")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}\Z")
_MODEL_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}\Z")
_DRIVE_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}\Z")
_SAFE_INBOX_FILENAME_RE = re.compile(r"^[^\x00-\x1f/\\]{1,160}\Z")
_ACOUSTIC_KEY_RE = re.compile(r"^[a-z0-9_]{1,40}\Z")
ALLOWED_SONG_EXTENSIONS = frozenset({"mp3", "wav", "ogg", "opus", "m4a", "flac"})
MIME_BY_SONG_EXTENSION = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "opus": "audio/opus",
    "m4a": "audio/mp4",
    "flac": "audio/flac",
}
ALLOWED_SONG_MIMES = frozenset(
    {
        "audio/mpeg",
        "audio/mp3",
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/ogg",
        "audio/opus",
        "audio/mp4",
        "audio/x-m4a",
        "audio/flac",
        "application/octet-stream",
    }
)
EXPLICIT_SONG_REQUEST_RE = re.compile(
    r"(?:唱歌|唱一首|唱首|唱给|唱一下|来首歌|来一首|点歌|唱《|再唱|献唱|翻唱|"
    r"sing\s+(?:a\s+song|me|for))",
    re.IGNORECASE,
)
NATURAL_SONG_CUE_RE = re.compile(
    r"(?:歌单|曲库|会唱|有什么歌|有啥歌|听你唱|想听.{0,4}唱|再来一首|换一首|"
    r"(?:用语音|给我|帮我|快|来|你)唱|"
    r"唱(?:什么|啥|哪首|这首|那首|段|一段|个|两句|几句|完整版|全曲|主歌|副歌|桥段|尾声)|"
    r"学歌|学唱|(?:主歌|副歌|桥段|尾声)\d*|"
    r"sing\s+(?:a\s+song|me|for|it|that|this))",
    re.IGNORECASE,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS song_library (
  id TEXT PRIMARY KEY,
  title TEXT UNIQUE NOT NULL,
  artist TEXT NOT NULL DEFAULT '',
  tags TEXT NOT NULL DEFAULT '',
  filename TEXT UNIQUE NOT NULL,
  mime_type TEXT NOT NULL,
  digest TEXT UNIQUE NOT NULL,
  byte_size INTEGER NOT NULL,
  duration_ms INTEGER NOT NULL,
  created REAL NOT NULL,
  drive_chorus_id TEXT NOT NULL DEFAULT '',
  drive_full_id TEXT NOT NULL DEFAULT '',
  source_origin TEXT NOT NULL DEFAULT 'local',
  last_used_at REAL NOT NULL DEFAULT 0,
  active_engine TEXT NOT NULL DEFAULT '',
  active_take TEXT NOT NULL DEFAULT '',
  takes_json TEXT NOT NULL DEFAULT '[]',
  audition_status TEXT NOT NULL DEFAULT 'none',
  review_note TEXT NOT NULL DEFAULT '',
  audition_meta_json TEXT NOT NULL DEFAULT '{}',
  sections_json TEXT NOT NULL DEFAULT '[]',
  full_duration_ms INTEGER NOT NULL DEFAULT 0
);
"""

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("drive_chorus_id", "TEXT NOT NULL DEFAULT ''"),
    ("drive_full_id", "TEXT NOT NULL DEFAULT ''"),
    ("source_origin", "TEXT NOT NULL DEFAULT 'local'"),
    ("last_used_at", "REAL NOT NULL DEFAULT 0"),
    ("active_engine", "TEXT NOT NULL DEFAULT ''"),
    ("active_take", "TEXT NOT NULL DEFAULT ''"),
    ("takes_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("audition_status", "TEXT NOT NULL DEFAULT 'none'"),
    ("review_note", "TEXT NOT NULL DEFAULT ''"),
    ("audition_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("sections_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("full_duration_ms", "INTEGER NOT NULL DEFAULT 0"),
)

_ENGINE_ALIASES: dict[str, str] = {
    "ying": "yingmusic_svc",
    "yingmusic": "yingmusic_svc",
    "yingmusic-svc": "yingmusic_svc",
    "seed": "seed_vc",
    "seedvc": "seed_vc",
    "seed-vc": "seed_vc",
    "both": "dual",
    "双引擎": "dual",
}

_TAKE_ALIASES: dict[str, str] = {
    "ying": "yingmusic_svc",
    "yingmusic": "yingmusic_svc",
    "yingmusic-svc": "yingmusic_svc",
    "seed": "seed_vc",
    "seedvc": "seed_vc",
    "seed-vc": "seed_vc",
}

_CHORUS_SEGMENT_ALIASES: frozenset[str] = frozenset(
    {"chorus", "default", "高潮", "默认", "默认高潮", "高潮版", "高潮段"}
)
_FULL_SEGMENT_ALIASES: frozenset[str] = frozenset(
    {"full", "完整", "完整版", "全曲", "整首", "整首歌"}
)
_TS_RANGE_RE = re.compile(
    r"^(\d+(?:[:：]\d+)?(?:\.\d+)?\s*(?:s|sec|秒)?)\s*"
    r"(?:[-~～—–]|到|至)\s*"
    r"(\d+(?:[:：]\d+)?(?:\.\d+)?\s*(?:s|sec|秒)?)\Z",
    re.IGNORECASE,
)
_TS_SINGLE_RE = re.compile(
    r"^(\d+(?:[:：]\d+)?(?:\.\d+)?\s*(?:s|sec|秒)?)\s*起?\Z",
    re.IGNORECASE,
)
_TS_MMSS_RE = re.compile(r"^(\d{1,2})[:：]([0-5]\d(?:\.\d{1,2})?)\Z")
_TS_SECONDS_RE = re.compile(r"^(\d{1,4}(?:\.\d{1,2})?)\s*(?:s|sec|秒)?\Z", re.IGNORECASE)
_NO_LETTER_JUNK_RE = re.compile(r"^[\d\s.:：\-+~～—–/]+\Z")
_BROKEN_COLON_RE = re.compile(r"\d[:：]\d")
_COMPACT_SEP_RE = re.compile(r"[\s_\-]+")
# Ordered so longer/more-specific prefixes (e.g. prechorus / 预副歌) match before chorus / 副歌.
_SECTION_FAMILY_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("prechorus", ("预副歌", "导歌", "prechorus")),
    ("verse", ("主歌", "verse")),
    ("chorus", ("副歌", "高潮", "chorus", "hook")),
    ("bridge", ("桥段", "bridge")),
    ("interlude", ("间奏", "interlude", "instrumental", "solo")),
    ("outro", ("尾声", "结尾", "尾奏", "outro", "ending")),
    ("intro", ("前奏", "开头", "开场", "引子", "intro", "opening")),
)


def _sha256_hex(data: bytes | bytearray | memoryview) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_bool_num(value: Any, *, name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric, not bool")
    return value


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _ext_from_filename(filename: str) -> str:
    if not isinstance(filename, str) or not filename.strip():
        return "mp3"
    _, dot, ext = Path(filename.strip()).name.rpartition(".")
    lowered = ext.lower()
    return lowered if (dot and lowered in ALLOWED_SONG_EXTENSIONS) else "mp3"


def explicit_song_request(*texts: str) -> bool:
    """Return True when message text explicitly asks Hakimi to sing a song."""
    return any(isinstance(t, str) and t and EXPLICIT_SONG_REQUEST_RE.search(t) for t in texts)


def natural_song_cue(*texts: str, song_titles: Iterable[str] = ()) -> bool:
    """Return True when message text cues singing, songbook lookup, or names a known song."""
    non_empty = [t for t in texts if isinstance(t, str) and t.strip()]
    if not non_empty:
        return False
    if any(EXPLICIT_SONG_REQUEST_RE.search(t) or NATURAL_SONG_CUE_RE.search(t) for t in non_empty):
        return True
    folded_titles = [
        title.strip().casefold()
        for title in song_titles
        if isinstance(title, str) and len(title.strip()) >= 2
    ]
    if not folded_titles:
        return False
    return any(title in text.casefold() for text in non_empty for title in folded_titles)


def _is_allowed_song_title_char(ch: str) -> bool:
    return ch in ALLOWED_SONG_TITLE_PUNCT or unicodedata.category(ch).startswith(("L", "M", "N"))


def is_valid_song_title(title: str) -> bool:
    """Validate canonical song title across multilingual text, digits, and safe punctuation."""
    if not isinstance(title, str):
        return False
    if not (1 <= len(title) <= MAX_SONG_TITLE_LEN):
        return False
    if title != title.strip():
        return False
    if "\r" in title or "\n" in title or "\t" in title:
        return False
    if title in {".", ".."} or "/" in title or "\\" in title:
        return False
    return all(_is_allowed_song_title_char(ch) for ch in title)


def validate_song_title(title: str) -> str:
    """Normalize whitespace and validate canonical song title."""
    if not isinstance(title, str):
        raise Rejected("invalid_song_title")
    normalized = " ".join(clean_text(title).split()).strip()
    if not is_valid_song_title(normalized):
        raise Rejected("invalid_song_title")
    return normalized


def validate_song_meta(raw: str | None, *, max_len: int) -> str:
    """Normalize optional song metadata (artist/tags) to safe single-line text."""
    if not isinstance(raw, str) or max_len <= 0:
        return ""
    cleaned = " ".join(clean_text(raw).split()).strip()
    return cleaned[:max_len].strip()


def validate_song_pitch(pitch: Any) -> int:
    """Validate RVC semitone pitch shift within [-24, 24]."""
    if isinstance(pitch, bool) or not isinstance(pitch, int):
        raise Rejected("invalid_song_pitch")
    if pitch < MIN_SONG_PITCH or pitch > MAX_SONG_PITCH:
        raise Rejected("invalid_song_pitch")
    return pitch


def normalize_cover_engine(raw: Any, *, allow_aliases: bool = False) -> str:
    """Validate and normalize cover synthesis engine identifier."""
    if raw is None:
        return DEFAULT_COVER_ENGINE
    if not isinstance(raw, str):
        raise Rejected("invalid_song_engine")
    cleaned = clean_text(raw).strip().lower()
    if not cleaned:
        return DEFAULT_COVER_ENGINE
    if allow_aliases:
        cleaned = _ENGINE_ALIASES.get(cleaned, cleaned)
    if cleaned not in AVAILABLE_COVER_ENGINES:
        raise Rejected("invalid_song_engine")
    return cleaned


def normalize_take_key(raw: Any, *, allow_aliases: bool = False) -> str:
    """Validate and normalize a path-safe take key or engine alias."""
    if not isinstance(raw, str):
        raise Rejected("invalid_song_take")
    cleaned = clean_text(raw).strip().lower()
    if allow_aliases:
        cleaned = _TAKE_ALIASES.get(cleaned, cleaned)
    if not cleaned or not TAKE_KEY_RE.fullmatch(cleaned):
        raise Rejected("invalid_song_take")
    return cleaned


def normalize_song_source_candidate(raw: str | None) -> str:
    """Normalize a BVID, Bilibili/YouTube URL, or exact candidate_id into `<provider>:<id>`."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise Rejected("invalid_song_source")
    if len(raw) > _SONG_SOURCE_MAX_LEN:
        raise Rejected("invalid_song_source")
    if any(
        ord(ch) < 32 or ord(ch) == 127 or ch in "\u2028\u2029" or unicodedata.category(ch) == "Cc"
        for ch in raw
    ):
        raise Rejected("invalid_song_source")
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        raise Rejected("invalid_song_source")

    if _EXACT_SONG_CANDIDATE_RE.fullmatch(cleaned):
        return cleaned

    bare_bvid = _BARE_BVID_RE.fullmatch(cleaned)
    if bare_bvid:
        return f"bilibili_public:{bare_bvid.group(1)}"

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        raise Rejected("invalid_song_source") from None

    if parsed.scheme.lower() not in {"http", "https"}:
        raise Rejected("invalid_song_source")
    host = parsed.netloc.lower()
    if host in _BILI_ALLOWED_HOSTS:
        bili_match = _BILI_VIDEO_PATH_RE.fullmatch(parsed.path)
        if bili_match:
            return f"bilibili_public:{bili_match.group(1)}"
        raise Rejected("invalid_song_source")
    if host in _YT_WATCH_ALLOWED_HOSTS and parsed.path == "/watch":
        v_vals = [val for key, val in parse_qsl(parsed.query, keep_blank_values=True) if key == "v"]
        if len(v_vals) == 1 and _YOUTUBE_ID_RE.fullmatch(v_vals[0]):
            return f"youtube:{v_vals[0]}"
        raise Rejected("invalid_song_source")
    if host == "youtu.be":
        yt_match = _YOUTU_BE_PATH_RE.fullmatch(parsed.path)
        if yt_match:
            return f"youtube:{yt_match.group(1)}"
        raise Rejected("invalid_song_source")

    raise Rejected("invalid_song_source")


def _sanitize_ref_voice(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise Rejected("invalid_ref_voice")
    cleaned = clean_text(raw).strip()
    if not cleaned:
        return ""
    if (
        len(cleaned) > 160
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_INBOX_FILENAME_RE.fullmatch(cleaned)
    ):
        raise Rejected("invalid_ref_voice")
    _, dot, ext = cleaned.rpartition(".")
    if not dot or ext.lower() not in ALLOWED_SONG_EXTENSIONS:
        raise Rejected("invalid_ref_voice")
    return cleaned


def sanitize_acoustic_metrics(raw: Any) -> dict[str, float | bool]:
    """Extract a bounded dictionary of finite numeric/bool acoustic metrics."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, float | bool] = {}
    for key, val in raw.items():
        if len(out) >= 20:
            break
        if not isinstance(key, str) or not _ACOUSTIC_KEY_RE.fullmatch(key):
            continue
        if isinstance(val, bool):
            out[key] = val
        elif isinstance(val, (int, float)) and math.isfinite(float(val)):
            out[key] = round(float(val), 4)
    return out


def sanitize_review_note(raw: Any) -> str:
    """Normalize a single-line bounded audition review note."""
    if not isinstance(raw, str):
        return ""
    cleaned = " ".join(clean_text(raw).split()).strip()
    return cleaned[:MAX_REVIEW_NOTE_LEN].strip()


def _sanitize_drive_id(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise Rejected("invalid_drive_file_id")
    cleaned = clean_text(raw).strip()
    if not cleaned:
        return ""
    if (
        len(cleaned) > 256
        or any(ch.isspace() for ch in cleaned)
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
    ):
        raise Rejected("invalid_drive_file_id")
    return cleaned


def _sanitize_inbox_filename(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise Rejected("invalid_song_audio")
    cleaned = clean_text(raw).strip()
    if not cleaned:
        return ""
    if len(cleaned) > 200 or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise Rejected("invalid_song_audio")
    return cleaned


def _safe_learn_upload_name(audio_filename: str, fallback_title: str) -> tuple[str, str]:
    raw_name = clean_text(audio_filename).strip() if isinstance(audio_filename, str) else ""
    base = Path(raw_name).name if raw_name else ""
    ext = "mp3"
    stem_raw = fallback_title
    if base:
        stem_part, dot, ext_part = base.rpartition(".")
        if dot:
            lowered = ext_part.lower()
            if lowered not in ALLOWED_SONG_EXTENSIONS:
                raise Rejected("invalid_song_audio")
            ext = lowered
            stem_raw = stem_part or fallback_title
        else:
            stem_raw = base
    safe_stem = re.sub(r"[^\w\-]+", "_", stem_raw).strip("_")
    safe_stem = (safe_stem or "track")[:60]
    return f"{safe_stem}.{ext}", MIME_BY_SONG_EXTENSION.get(ext, "application/octet-stream")


def validate_clip_window(start_sec: float, duration_sec: float) -> tuple[float, float]:
    """Validate optional clip trim offsets before invoking ffmpeg."""
    if isinstance(start_sec, bool) or isinstance(duration_sec, bool):
        raise Rejected("invalid_song_clip")
    try:
        start = float(start_sec)
        dur = float(duration_sec)
    except (TypeError, ValueError):
        raise Rejected("invalid_song_clip") from None
    if not (math.isfinite(start) and math.isfinite(dur)):
        raise Rejected("invalid_song_clip")
    if start < 0.0 or start > 600.0 or dur < 5.0 or dur > MAX_SONG_DURATION_SECONDS:
        raise Rejected("invalid_song_clip")
    return start, dur


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _safe_optional_drive_id(raw: Any) -> str:
    try:
        return _sanitize_drive_id(raw or "")
    except Rejected:
        return ""


def _safe_finite_float(raw: Any) -> float:
    try:
        val = float(raw or 0.0)
        return val if math.isfinite(val) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _take_is_playable(take: dict[str, Any]) -> bool:
    return (
        take.get("status") == "succeeded"
        and bool(take.get("drive_chorus_id"))
        and isinstance(take.get("digest"), str)
        and bool(_SHA256_RE.fullmatch(take["digest"]))
        and isinstance(take.get("byte_size"), int)
        and not isinstance(take.get("byte_size"), bool)
        and 0 < take["byte_size"] <= MAX_STORED_SONG_BYTES
        and isinstance(take.get("duration_ms"), int)
        and not isinstance(take.get("duration_ms"), bool)
        and MIN_SONG_DURATION_MS <= take["duration_ms"] <= 60_000
    )


def _normalize_single_take(item: Any, seen_keys: set[str]) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    raw_engine = str(item.get("engine") or "").strip().lower()
    if raw_engine not in SINGLE_COVER_ENGINES:
        return None
    raw_key = str(item.get("key") or raw_engine).strip().lower()
    if not TAKE_KEY_RE.fullmatch(raw_key) or raw_key in seen_keys:
        return None
    status = str(item.get("status") or "").strip().lower()
    if status not in {"succeeded", "failed"}:
        return None
    digest = str(item.get("digest") or "").strip().lower()
    if digest and not _SHA256_RE.fullmatch(digest):
        digest = ""
    raw_err = str(item.get("error_code") or "").strip()
    error_code = raw_err[:48] if re.fullmatch(r"[a-z0-9_.-]{1,48}", raw_err) else ""
    return {
        "key": raw_key,
        "engine": raw_engine,
        "status": status,
        "digest": digest,
        "byte_size": _safe_nonneg_int(item.get("byte_size")),
        "duration_ms": _safe_nonneg_int(item.get("duration_ms")),
        "drive_chorus_id": _safe_optional_drive_id(item.get("drive_chorus_id")),
        "drive_full_id": _safe_optional_drive_id(item.get("drive_full_id")),
        "error_code": error_code,
        "acoustic_metrics": sanitize_acoustic_metrics(item.get("acoustic_metrics")),
        "created": _safe_finite_float(item.get("created")),
    }


def normalize_song_takes(raw_takes: Any) -> list[dict[str, Any]]:
    """Validate and normalize archived candidate takes for a song entry."""
    if not isinstance(raw_takes, list):
        return []
    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for item in raw_takes:
        if len(out) >= MAX_SONG_TAKES:
            break
        take = _normalize_single_take(item, seen_keys)
        if take is not None:
            seen_keys.add(take["key"])
            out.append(take)
    return out


def format_timestamp_mmss(seconds: float) -> str:
    """Format a non-negative timestamp in seconds as compact `m:ss` (e.g. `0:04`, `1:13`)."""
    total = max(0, int(round(float(seconds))))
    mins, secs = divmod(total, 60)
    return f"{mins}:{secs:02d}"


def format_section_compact(section: dict[str, Any]) -> str:
    """Format one normalized section entry as compact prompt text (`主歌1 0:04-0:44`)."""
    name = str(section.get("name") or "").strip()
    start = format_timestamp_mmss(float(section.get("start_sec") or 0.0))
    end = format_timestamp_mmss(float(section.get("end_sec") or 0.0))
    return f"{name} {start}-{end}"


def normalize_song_sections(raw: Any, *, max_duration_sec: float = 900.0) -> list[dict[str, Any]]:
    """Validate, sanitize, sort, and bound song section timestamp annotations."""
    if isinstance(max_duration_sec, bool) or not isinstance(max_duration_sec, (int, float)):
        return []
    max_dur = float(max_duration_sec)
    if not math.isfinite(max_dur) or max_dur <= 0.0:
        return []
    if not isinstance(raw, list):
        return []
    cleaned_items: list[dict[str, Any]] = []
    for item in raw[:64]:
        if not isinstance(item, dict):
            continue
        raw_name = item.get("name")
        if not isinstance(raw_name, str):
            continue
        name = " ".join(clean_text(raw_name).split()).strip()[:MAX_SECTION_NAME_CHARS].strip()
        if not name:
            continue
        raw_start = item.get("start_sec")
        raw_end = item.get("end_sec")
        if (
            isinstance(raw_start, bool)
            or isinstance(raw_end, bool)
            or not isinstance(raw_start, (int, float))
            or not isinstance(raw_end, (int, float))
        ):
            continue
        start = float(raw_start)
        end = float(raw_end)
        if not (math.isfinite(start) and math.isfinite(end)):
            continue
        if start < 0.0 or end <= start or end > max_dur:
            continue
        if (end - start) < MIN_SECTION_SPAN_SECONDS:
            continue
        start_r = round(start, 3)
        end_r = min(round(end, 3), round(max_dur, 3))
        if (end_r - start_r) < MIN_SECTION_SPAN_SECONDS:
            continue
        cleaned_items.append({"name": name, "start_sec": start_r, "end_sec": end_r})
    cleaned_items.sort(key=lambda s: (s["start_sec"], s["end_sec"], s["name"]))
    return cleaned_items[:MAX_SONG_SECTIONS]


def _parse_timestamp_atom(token: str) -> float | None:
    cleaned = token.strip()
    if not cleaned:
        return None
    m_mmss = _TS_MMSS_RE.fullmatch(cleaned)
    if m_mmss:
        mins = int(m_mmss.group(1))
        secs = float(m_mmss.group(2))
        total = mins * 60.0 + secs
        return round(total, 3) if 0.0 <= total <= 900.0 else None
    m_sec = _TS_SECONDS_RE.fullmatch(cleaned)
    if m_sec:
        total = float(m_sec.group(1))
        return round(total, 3) if 0.0 <= total <= 900.0 else None
    return None


def parse_sing_segment(raw: str | None) -> dict[str, Any]:
    """Parse an optional singing segment selector into chorus / full / range / section."""
    if raw is None or not isinstance(raw, str):
        return {"kind": "chorus"}
    cleaned = " ".join(clean_text(raw).split()).strip()[:40].strip()
    if not cleaned:
        return {"kind": "chorus"}
    folded = cleaned.casefold()
    if folded in _CHORUS_SEGMENT_ALIASES:
        return {"kind": "chorus"}
    if folded in _FULL_SEGMENT_ALIASES:
        return {"kind": "full"}
    if cleaned.startswith(("-", "+")):
        return {"kind": "chorus"}

    m_range = _TS_RANGE_RE.fullmatch(cleaned)
    if m_range:
        start_sec = _parse_timestamp_atom(m_range.group(1))
        end_sec = _parse_timestamp_atom(m_range.group(2))
        if (
            start_sec is None
            or end_sec is None
            or end_sec <= start_sec
            or (end_sec - start_sec) < MIN_SECTION_SPAN_SECONDS
        ):
            return {"kind": "chorus"}
        return {
            "kind": "range",
            "start_sec": start_sec,
            "end_sec": end_sec,
            "label": f"{format_timestamp_mmss(start_sec)}-{format_timestamp_mmss(end_sec)}",
        }

    m_single = _TS_SINGLE_RE.fullmatch(cleaned)
    if m_single:
        start_sec = _parse_timestamp_atom(m_single.group(1))
        if start_sec is None:
            return {"kind": "chorus"}
        return {
            "kind": "range",
            "start_sec": start_sec,
            "end_sec": None,
            "label": f"{format_timestamp_mmss(start_sec)}起",
        }

    if _NO_LETTER_JUNK_RE.fullmatch(cleaned) or _BROKEN_COLON_RE.search(cleaned):
        return {"kind": "chorus"}
    if not any(unicodedata.category(ch).startswith("L") for ch in cleaned):
        return {"kind": "chorus"}

    query = cleaned[:MAX_SECTION_NAME_CHARS].strip()
    if not query:
        return {"kind": "chorus"}
    return {"kind": "section", "query": query}


def _section_family_and_index(text: str) -> tuple[str | None, str]:
    compact = _COMPACT_SEP_RE.sub("", text.casefold())
    for family, aliases in _SECTION_FAMILY_ALIASES:
        for alias in aliases:
            if compact.startswith(alias):
                rest = compact[len(alias) :]
                if not rest or rest.isdigit():
                    return family, rest
    return None, ""


def match_song_section(sections: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """Match a named section request against a song's normalized section list."""
    if not isinstance(sections, list) or not sections or not isinstance(query, str):
        return None
    cleaned = " ".join(clean_text(query).split()).strip()
    if not cleaned:
        return None
    q_fold = cleaned.casefold()
    q_compact = _COMPACT_SEP_RE.sub("", q_fold)

    valid_sections = [
        sec for sec in sections if isinstance(sec, dict) and isinstance(sec.get("name"), str)
    ]
    if not valid_sections:
        return None

    # 1) Case-insensitive exact match, then whitespace/separator-insensitive exact match.
    for sec in valid_sections:
        if sec["name"].casefold() == q_fold:
            return sec
    for sec in valid_sections:
        if _COMPACT_SEP_RE.sub("", sec["name"].casefold()) == q_compact:
            return sec

    # 2) Semantic family / alias match (supporting Chinese & English aliases + numbers).
    q_family, q_num = _section_family_and_index(cleaned)
    if q_family is not None:
        family_matches: list[tuple[dict[str, Any], str]] = []
        for sec in valid_sections:
            sec_family, sec_num = _section_family_and_index(sec["name"])
            if sec_family == q_family:
                family_matches.append((sec, sec_num))
        if q_num:
            for sec, sec_num in family_matches:
                if sec_num == q_num:
                    return sec
            try:
                idx = int(q_num) - 1
            except ValueError:
                idx = -1
            if 0 <= idx < len(family_matches):
                return family_matches[idx][0]
            return None
        if family_matches:
            if q_family == "outro":
                return family_matches[-1][0]
            return family_matches[0][0]
        if q_family == "intro" and q_compact in {"开头", "intro", "opening", "开场"}:
            return valid_sections[0]

    # 3) Prefix match fallback.
    for sec in valid_sections:
        if sec["name"].casefold().startswith(q_fold):
            return sec
    return None


def resolve_active_drive_full_id(entry: dict[str, Any]) -> str:
    """Return the active take's `drive_full_id`, falling back to the entry's `drive_full_id`."""
    active_take = str(entry.get("active_take") or "").strip()
    takes = entry.get("takes")
    if active_take and isinstance(takes, list):
        for take in takes:
            if isinstance(take, dict) and take.get("key") == active_take:
                take_full = str(take.get("drive_full_id") or "").strip()
                if take_full:
                    return take_full
                break
    return str(entry.get("drive_full_id") or "").strip()


def sanitize_audition_meta(raw: Any) -> dict[str, Any]:
    """Keep only bounded non-sensitive audition metadata for SQLite storage."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in (
        "selected_engine",
        "selected_take",
        "engine_requested",
        "model_lane",
        "pick_reason",
    ):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = " ".join(clean_text(val).split()).strip()[:200]
    ab_order = raw.get("ab_order")
    if isinstance(ab_order, list) and len(ab_order) <= 4:
        clean_order = [
            str(x).strip()[:32]
            for x in ab_order
            if isinstance(x, str) and TAKE_KEY_RE.fullmatch(x.strip())
        ]
        if clean_order:
            out["ab_order"] = clean_order
    for bool_key in ("manual_override",):
        if isinstance(raw.get(bool_key), bool):
            out[bool_key] = raw[bool_key]
    for ts_key in ("reviewed_at", "switched_at"):
        val = raw.get(ts_key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            out[ts_key] = round(float(val), 3)
    return out


def is_valid_song_entry(row: dict[str, Any]) -> bool:
    """Verify structural integrity of one hydrated songbook row."""
    drive_chorus_id = row.get("drive_chorus_id", "")
    drive_full_id = row.get("drive_full_id", "")
    source_origin = row.get("source_origin", "local")
    last_used_at = row.get("last_used_at", 0.0)
    return (
        isinstance(row.get("id"), str)
        and bool(SONG_ID_RE.fullmatch(row["id"]))
        and isinstance(row.get("title"), str)
        and is_valid_song_title(row["title"])
        and row.get("filename") == f"{row['id']}.mp3"
        and row.get("mime_type") == "audio/mpeg"
        and isinstance(row.get("digest"), str)
        and bool(_SHA256_RE.fullmatch(row["digest"]))
        and isinstance(row.get("byte_size"), int)
        and not isinstance(row.get("byte_size"), bool)
        and 0 < row["byte_size"] <= MAX_STORED_SONG_BYTES
        and isinstance(row.get("duration_ms"), int)
        and not isinstance(row.get("duration_ms"), bool)
        and MIN_SONG_DURATION_MS <= row["duration_ms"] <= 60_000
        and isinstance(drive_chorus_id, str)
        and isinstance(drive_full_id, str)
        and isinstance(source_origin, str)
        and isinstance(last_used_at, (int, float))
        and not isinstance(last_used_at, bool)
        and math.isfinite(float(last_used_at))
    )


def _load_json_field(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def hydrate_song_row(row: Any) -> dict[str, Any]:
    """Convert a SQLite row into an in-memory normalized song entry dict."""
    item = dict(row)
    item["drive_chorus_id"] = str(item.get("drive_chorus_id") or "").strip()
    item["drive_full_id"] = str(item.get("drive_full_id") or "").strip()
    item["source_origin"] = str(item.get("source_origin") or "local").strip() or "local"
    try:
        item["last_used_at"] = float(item.get("last_used_at") or 0.0)
    except (TypeError, ValueError):
        item["last_used_at"] = 0.0
    item["_last_used_persisted_at"] = item["last_used_at"]
    item["active_engine"] = str(item.get("active_engine") or "").strip()
    item["active_take"] = str(item.get("active_take") or "").strip()
    raw_status = str(item.get("audition_status") or "none").strip()
    item["audition_status"] = raw_status if raw_status in AUDITION_STATUSES else "none"
    item["review_note"] = sanitize_review_note(item.get("review_note") or "")
    item["takes"] = normalize_song_takes(_load_json_field(item.get("takes_json"), []))
    item["audition_meta"] = sanitize_audition_meta(
        _load_json_field(item.get("audition_meta_json"), {})
    )
    item["full_duration_ms"] = _safe_nonneg_int(item.get("full_duration_ms"))
    item["sections"] = normalize_song_sections(_load_json_field(item.get("sections_json"), []))
    return item


def format_public_take(take: dict[str, Any], *, active_take: str) -> dict[str, Any]:
    """Render an archived candidate take for public/admin JSON responses."""
    return {
        "key": take["key"],
        "engine": take["engine"],
        "status": take["status"],
        "active": bool(active_take and take["key"] == active_take),
        "playable": _take_is_playable(take),
        "duration_ms": int(take.get("duration_ms") or 0),
        "byte_size": int(take.get("byte_size") or 0),
        "drive_backed": bool(take.get("drive_chorus_id")),
        "drive_full_backed": bool(take.get("drive_full_id")),
        "error_code": str(take.get("error_code") or ""),
        "acoustic_metrics": dict(take.get("acoustic_metrics") or {}),
    }


def format_public_song(entry: dict[str, Any]) -> dict[str, Any]:
    """Render a songbook entry for public/admin JSON responses."""
    source_origin = str(entry.get("source_origin") or "local")
    active_engine = str(entry.get("active_engine") or "").strip()
    if not active_engine:
        active_engine = "local" if source_origin == "local" else "rvc"
    active_take = str(entry.get("active_take") or "").strip()
    takes = entry.get("takes") if isinstance(entry.get("takes"), list) else []
    audition_meta = (
        entry.get("audition_meta") if isinstance(entry.get("audition_meta"), dict) else {}
    )
    audition_status = str(entry.get("audition_status") or "none").strip()
    if audition_status not in AUDITION_STATUSES:
        audition_status = "none"
    has_full = bool(resolve_active_drive_full_id(entry))
    sections = entry.get("sections") if isinstance(entry.get("sections"), list) else []
    full_duration_ms = _safe_nonneg_int(entry.get("full_duration_ms"))
    return {
        "id": entry["id"],
        "title": entry["title"],
        "artist": entry["artist"],
        "tags": entry["tags"],
        "byte_size": entry["byte_size"],
        "duration_ms": entry["duration_ms"],
        "created": entry["created"],
        "cached_local": bool(entry.get("cached_local", False)),
        "drive_backed": bool(entry.get("drive_chorus_id")),
        "drive_full_backed": has_full,
        "full_backed": has_full,
        "full_duration_ms": full_duration_ms,
        "sections": [dict(sec) for sec in sections],
        "source_origin": source_origin,
        "active_engine": active_engine,
        "active_take": active_take,
        "audition_status": audition_status,
        "audition_selected_engine": str(audition_meta.get("selected_engine") or ""),
        "review_note": str(entry.get("review_note") or ""),
        "takes": [format_public_take(take, active_take=active_take) for take in takes],
    }


class RvcCoverJobPayload(BaseModel):
    """Strict payload schema for Colab `rvc_cover` jobs registered by `song_studio`."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=80)
    artist: str = Field(default="", max_length=60)
    tags: str = Field(default="", max_length=120)
    engine: CoverEngine = DEFAULT_COVER_ENGINE
    ref_voice: str = Field(default="", max_length=160)
    ref_audio_file_id: str = Field(default="", max_length=128)
    svc_steps: int | None = Field(default=None, ge=10, le=100)
    pitch: int = Field(default=0, ge=MIN_SONG_PITCH, le=MAX_SONG_PITCH)
    auto_search: bool = False
    query: str = Field(default="", max_length=120)
    inbox_file_id: str = Field(default="", max_length=128)
    inbox_filename: str = Field(default="", max_length=160)
    chorus_anchor: str = Field(default="", max_length=120)
    start_sec: str | float | int = "auto"
    duration_sec: float = Field(default=50.0, ge=5.0, le=56.0, allow_inf_nan=False)
    fallback_start_sec: float = Field(default=60.0, ge=0.0, le=600.0, allow_inf_nan=False)
    model_name: str = Field(default="hakimi", pattern=r"^[a-z0-9_-]{1,32}$")
    index_rate: float = Field(default=RVC_DEFAULT_INDEX_RATE, ge=0.0, le=1.0, allow_inf_nan=False)
    protect: float = Field(default=RVC_DEFAULT_PROTECT, ge=0.0, le=0.5, allow_inf_nan=False)
    volume_envelope: float = Field(
        default=RVC_DEFAULT_VOLUME_ENVELOPE, ge=0.0, le=1.0, allow_inf_nan=False
    )
    backing_gain_db: float = Field(
        default=DEFAULT_BACKING_GAIN_DB,
        ge=MIN_BACKING_GAIN_DB,
        le=MAX_BACKING_GAIN_DB,
        allow_inf_nan=False,
    )
    skip_backing: bool = RVC_DEFAULT_SKIP_BACKING
    skip_dereverb: bool = RVC_DEFAULT_SKIP_DEREVERB

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        cleaned = " ".join(value.split()).strip()
        if not cleaned:
            raise ValueError("title cannot be empty")
        return cleaned

    @field_validator(
        "pitch",
        "svc_steps",
        "duration_sec",
        "fallback_start_sec",
        "index_rate",
        "protect",
        "volume_envelope",
        "backing_gain_db",
        mode="before",
    )
    @classmethod
    def _check_numeric_not_bool(cls, value: Any, info: Any) -> Any:
        if value is None and info.field_name == "svc_steps":
            return None
        return _reject_bool_num(value, name=str(info.field_name))

    @field_validator("skip_backing", "skip_dereverb", mode="before")
    @classmethod
    def _check_bool_flags(cls, value: Any, info: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError(f"{info.field_name} must be a boolean")
        return value

    @field_validator("inbox_file_id", "ref_audio_file_id")
    @classmethod
    def _check_drive_file_id(cls, value: str, info: Any) -> str:
        cleaned = value.strip()
        if cleaned and (cleaned.lower() == "root" or not _DRIVE_FILE_ID_RE.fullmatch(cleaned)):
            raise ValueError(f"invalid {info.field_name}")
        return cleaned

    @field_validator("inbox_filename")
    @classmethod
    def _check_inbox_filename(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if (
            ".." in cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or not _SAFE_INBOX_FILENAME_RE.fullmatch(cleaned)
        ):
            raise ValueError("invalid inbox_filename")
        return cleaned

    @field_validator("ref_voice")
    @classmethod
    def _check_ref_voice(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if (
            ".." in cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or not _SAFE_INBOX_FILENAME_RE.fullmatch(cleaned)
        ):
            raise ValueError("invalid ref_voice")
        _, dot, ext = cleaned.rpartition(".")
        if not dot or ext.lower() not in ALLOWED_SONG_EXTENSIONS:
            raise ValueError("invalid ref_voice")
        return cleaned


class RvcTrainJobPayload(BaseModel):
    """Strict payload schema for Colab `rvc_train` jobs registered by `song_studio`."""

    model_config = ConfigDict(extra="forbid")

    model_name: str = Field(default="hakimi", pattern=r"^[a-z0-9_-]{1,32}$")
    epochs: int = Field(default=150, ge=10, le=1000)
    save_every: int = Field(default=30, ge=5, le=500)
    batch_size: int = Field(default=12, ge=1, le=32)
    sample_rate: Literal[32000, 40000, 48000] = 48000
    force_dataset: bool = False


def validate_rvc_cover_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize an `rvc_cover` job payload for ColabComputeHub.

    Pre-GPU source retrieval belongs strictly in `song_finder` / `song_studio`;
    Colab `rvc_cover` jobs only accept an already-prepared Drive inbox source.
    """
    if not isinstance(payload, dict):
        raise Rejected("colab_invalid_job")
    try:
        parsed = RvcCoverJobPayload.model_validate(payload)
    except ValidationError:
        raise Rejected("colab_invalid_job") from None
    if parsed.auto_search or (not parsed.inbox_file_id and not parsed.inbox_filename):
        raise Rejected("song_source_required")
    return parsed.model_dump(mode="json")


def validate_rvc_train_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize an `rvc_train` job payload for ColabComputeHub."""
    if not isinstance(payload, dict):
        raise Rejected("colab_invalid_job")
    try:
        parsed = RvcTrainJobPayload.model_validate(payload)
    except ValidationError:
        raise Rejected("colab_invalid_job") from None
    return parsed.model_dump(mode="json")


@dataclass(frozen=True)
class ValidatedCoverRegistration:
    title: str
    artist: str
    tags: str
    digest: str
    byte_size: int
    duration_ms: int
    drive_chorus_id: str
    drive_full_id: str
    chorus_bytes: bytes | None
    active_engine: str
    active_take: str
    takes: list[dict[str, Any]]
    audition_status: str
    review_note: str
    audition_meta: dict[str, Any]


def _resolve_active_take_and_engine(
    *,
    clean_takes: list[dict[str, Any]],
    active_take: str,
    active_engine: str,
    clean_digest: str,
    clean_chorus_id: str,
) -> tuple[str, str]:
    clean_active_take = ""
    if isinstance(active_take, str) and active_take.strip():
        cand_key = active_take.strip().lower()
        if TAKE_KEY_RE.fullmatch(cand_key):
            clean_active_take = cand_key
    if not clean_active_take and clean_takes:
        clean_active_take = next(
            (
                t["key"]
                for t in clean_takes
                if t["status"] == "succeeded"
                and (t.get("digest") == clean_digest or t.get("drive_chorus_id") == clean_chorus_id)
            ),
            "",
        )
    clean_active_engine = str(active_engine or "").strip().lower()
    if clean_active_engine not in SINGLE_COVER_ENGINES:
        matched_take = next((t for t in clean_takes if t["key"] == clean_active_take), None)
        clean_active_engine = matched_take["engine"] if matched_take else "rvc"
    return clean_active_take, clean_active_engine


def validate_colab_cover_inputs(
    *,
    title: str,
    artist: str,
    tags: str,
    digest: str,
    byte_size: int,
    duration_ms: int,
    drive_chorus_id: str,
    drive_full_id: str,
    chorus_bytes: bytes | None,
    active_engine: str,
    active_take: str,
    takes: list[dict[str, Any]] | None,
    audition_status: str,
    review_note: str,
    audition_meta: dict[str, Any] | None,
    is_valid_mp3: Any,
) -> ValidatedCoverRegistration:
    """Validate and normalize inputs for registering a Colab-synthesized cover."""
    clean_title = validate_song_title(title)
    clean_artist = validate_song_meta(artist, max_len=40)
    clean_tags = validate_song_meta(tags, max_len=80)
    clean_digest = str(digest).strip().lower() if isinstance(digest, str) else ""
    if not _SHA256_RE.fullmatch(clean_digest):
        raise Rejected("invalid_song_audio")
    if (
        isinstance(byte_size, bool)
        or not isinstance(byte_size, int)
        or byte_size <= 0
        or byte_size > MAX_STORED_SONG_BYTES
    ):
        raise Rejected("invalid_song_audio")
    if (
        isinstance(duration_ms, bool)
        or not isinstance(duration_ms, int)
        or duration_ms < MIN_SONG_DURATION_MS
        or duration_ms > 60_000
    ):
        raise Rejected("invalid_song_duration")
    clean_chorus_id = _sanitize_drive_id(drive_chorus_id)
    if not clean_chorus_id:
        raise Rejected("invalid_drive_file_id")
    clean_full_id = _sanitize_drive_id(drive_full_id)

    validated_bytes: bytes | None = None
    if chorus_bytes is not None:
        if not isinstance(chorus_bytes, (bytes, bytearray)) or not chorus_bytes:
            raise Rejected("invalid_song_audio")
        validated_bytes = bytes(chorus_bytes)
        if (
            len(validated_bytes) != byte_size
            or len(validated_bytes) > MAX_STORED_SONG_BYTES
            or not is_valid_mp3(validated_bytes)
            or hashlib.sha256(validated_bytes).hexdigest() != clean_digest
        ):
            raise Rejected("invalid_song_audio")

    clean_takes = normalize_song_takes(takes) if takes is not None else []
    clean_active_take, clean_active_engine = _resolve_active_take_and_engine(
        clean_takes=clean_takes,
        active_take=active_take,
        active_engine=active_engine,
        clean_digest=clean_digest,
        clean_chorus_id=clean_chorus_id,
    )
    clean_audition_status = str(audition_status or "none").strip()
    if clean_audition_status not in AUDITION_STATUSES:
        clean_audition_status = "none"

    return ValidatedCoverRegistration(
        title=clean_title,
        artist=clean_artist,
        tags=clean_tags,
        digest=clean_digest,
        byte_size=byte_size,
        duration_ms=duration_ms,
        drive_chorus_id=clean_chorus_id,
        drive_full_id=clean_full_id,
        chorus_bytes=validated_bytes,
        active_engine=clean_active_engine,
        active_take=clean_active_take,
        takes=clean_takes,
        audition_status=clean_audition_status,
        review_note=sanitize_review_note(review_note),
        audition_meta=sanitize_audition_meta(audition_meta),
    )


@dataclass(frozen=True)
class ParsedLearnParams:
    title: str
    artist: str
    engine: str
    ref_voice: str
    ref_audio_file_id: str
    gpu: str | None
    payload: dict[str, Any]


@dataclass(frozen=True)
class ParsedLearnSource:
    prepared_upload: tuple[bytes | bytearray | memoryview, str, str] | None
    inbox_filename: str
    inbox_file_id: str
    candidate_id: str = ""


def _parse_optional_learn_floats(
    *,
    index_rate: float | None,
    protect: float | None,
    volume_envelope: float | None,
    backing_gain_db: float | None,
) -> dict[str, float]:
    out: dict[str, float] = {}
    for param_name, raw_val, lo, hi in (
        ("index_rate", index_rate, 0.0, 1.0),
        ("protect", protect, 0.0, 0.5),
        ("volume_envelope", volume_envelope, 0.0, 1.0),
        ("backing_gain_db", backing_gain_db, MIN_BACKING_GAIN_DB, MAX_BACKING_GAIN_DB),
    ):
        if raw_val is None:
            continue
        if isinstance(raw_val, bool):
            raise Rejected("colab_invalid_job")
        try:
            fval = float(raw_val)
        except (TypeError, ValueError):
            raise Rejected("colab_invalid_job") from None
        if not math.isfinite(fval) or not (lo <= fval <= hi):
            raise Rejected("colab_invalid_job")
        out[param_name] = fval
    return out


def _parse_optional_learn_bools(
    *,
    skip_backing: bool | None,
    skip_dereverb: bool | None,
) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for flag_name, flag_val in (
        ("skip_backing", skip_backing),
        ("skip_dereverb", skip_dereverb),
    ):
        if flag_val is not None:
            if not isinstance(flag_val, bool):
                raise Rejected("colab_invalid_job")
            out[flag_name] = flag_val
    return out


def _parse_learn_gpu(gpu: str | None) -> str | None:
    if gpu is None:
        return None
    if not isinstance(gpu, str):
        raise Rejected("colab_gpu_not_allowed")
    normalized = gpu.strip().upper()
    if not normalized:
        return None
    if normalized not in RVC_COVER_ALLOWED_GPUS:
        raise Rejected("colab_gpu_not_allowed")
    return normalized


def parse_learn_song_params(
    *,
    title: str,
    artist: str,
    tags: str,
    pitch: int,
    engine: str,
    ref_voice: str,
    ref_audio_file_id: str,
    svc_steps: int | None,
    model_name: str,
    index_rate: float | None,
    protect: float | None,
    volume_envelope: float | None,
    backing_gain_db: float | None,
    skip_backing: bool | None,
    skip_dereverb: bool | None,
    gpu: str | None,
) -> ParsedLearnParams:
    """Validate and pack learn-song metadata and synthesis options."""
    clean_title = validate_song_title(title)
    clean_artist = validate_song_meta(artist, max_len=40)
    clean_tags = validate_song_meta(tags, max_len=80)
    clean_pitch = validate_song_pitch(pitch)
    clean_engine = normalize_cover_engine(engine)
    clean_ref_voice = _sanitize_ref_voice(ref_voice)
    clean_ref_audio_id = _sanitize_drive_id(ref_audio_file_id)
    if clean_ref_audio_id.lower() == "root":
        raise Rejected("invalid_drive_file_id")

    clean_model_name = (
        str(model_name or "hakimi").strip() if isinstance(model_name, str) else ""
    ) or "hakimi"
    if not _MODEL_NAME_RE.fullmatch(clean_model_name):
        raise Rejected("colab_invalid_job")

    clean_svc_steps: int | None = None
    if svc_steps is not None:
        if isinstance(svc_steps, bool) or not isinstance(svc_steps, int):
            raise Rejected("colab_invalid_job")
        if not (10 <= svc_steps <= 100):
            raise Rejected("colab_invalid_job")
        clean_svc_steps = svc_steps

    clean_gpu = _parse_learn_gpu(gpu)
    optional_floats = _parse_optional_learn_floats(
        index_rate=index_rate,
        protect=protect,
        volume_envelope=volume_envelope,
        backing_gain_db=backing_gain_db,
    )
    optional_bools = _parse_optional_learn_bools(
        skip_backing=skip_backing,
        skip_dereverb=skip_dereverb,
    )

    payload: dict[str, Any] = {
        "title": clean_title,
        "artist": clean_artist,
        "tags": clean_tags,
        "engine": clean_engine,
        "pitch": clean_pitch,
    }
    if clean_ref_voice:
        payload["ref_voice"] = clean_ref_voice
    if clean_ref_audio_id:
        payload["ref_audio_file_id"] = clean_ref_audio_id
    if clean_svc_steps is not None:
        payload["svc_steps"] = clean_svc_steps
    if clean_model_name != "hakimi":
        payload["model_name"] = clean_model_name
    payload.update(optional_floats)
    payload.update(optional_bools)

    return ParsedLearnParams(
        title=clean_title,
        artist=clean_artist,
        engine=clean_engine,
        ref_voice=clean_ref_voice,
        ref_audio_file_id=clean_ref_audio_id,
        gpu=clean_gpu,
        payload=payload,
    )


def parse_learn_song_source(
    *,
    clean_title: str,
    audio_bytes: bytes | None,
    audio_filename: str,
    inbox_filename: str,
    inbox_file_id: str,
    auto_search: bool,
    max_learn_upload_bytes: int,
    candidate_id: str = "",
) -> ParsedLearnSource:
    """Validate audio upload, Drive inbox, or direct candidate source parameters for learn-song."""
    clean_candidate = normalize_song_source_candidate(candidate_id)
    if audio_bytes is not None:
        if not isinstance(audio_bytes, (bytes, bytearray, memoryview)) or not audio_bytes:
            raise Rejected("invalid_song_audio")
        if len(audio_bytes) > max_learn_upload_bytes:
            raise Rejected("song_upload_too_large")
        safe_name, mime_type = _safe_learn_upload_name(audio_filename, clean_title)
        return ParsedLearnSource(
            prepared_upload=(audio_bytes, safe_name, mime_type),
            inbox_filename="",
            inbox_file_id="",
            candidate_id="",
        )
    clean_inbox_name = _sanitize_inbox_filename(inbox_filename)
    clean_inbox_id = _sanitize_drive_id(inbox_file_id)
    if not clean_inbox_name and not clean_inbox_id and not clean_candidate and not auto_search:
        raise Rejected("song_source_required")
    return ParsedLearnSource(
        prepared_upload=None,
        inbox_filename=clean_inbox_name,
        inbox_file_id=clean_inbox_id,
        candidate_id=clean_candidate,
    )
