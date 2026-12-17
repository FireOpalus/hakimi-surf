"""Bounded, locally administered cover songbook for voice singing delivery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import song_remote as _remote
from .security import Rejected, clean_text
from .song_media import (
    NormalizedSong,
    _is_valid_mp3_bytes,
    _run_subprocess,
    normalize_song_audio,
    probe_audio_duration_ms,
    slice_song_clip,
    transcode_mp3_to_ogg_opus,
    validate_downloaded_mp3,
)
from .song_schemas import (
    _ACOUSTIC_KEY_RE,
    _DRIVE_FILE_ID_RE,
    _INBOX_STREAM_CHUNK_BYTES,
    _INBOX_STREAM_THRESHOLD_BYTES,
    _MIGRATION_COLUMNS,
    _MODEL_NAME_RE,
    _SAFE_INBOX_FILENAME_RE,
    _SHA256_RE,
    _SONG_FINDER_CANDIDATE_ID_RE,
    _SONG_FINDER_UNAVAILABLE_ERRORS,
    _TAKE_PREVIEW_CACHE_MAX_BYTES,
    _TAKE_PREVIEW_CACHE_MAX_ITEMS,
    ALLOWED_SONG_EXTENSIONS,
    ALLOWED_SONG_MIMES,
    ALLOWED_SONG_TITLE_PUNCT,
    AUDITION_STATUSES,
    AVAILABLE_COVER_ENGINES,
    CACHE_EVICT_INTERVAL_SECONDS,
    DEFAULT_BACKING_GAIN_DB,
    DEFAULT_COVER_ENGINE,
    DEFAULT_FULL_SONG_CACHE_MAX_BYTES,
    DEFAULT_SONG_CACHE_MAX_BYTES,
    DRIVE_PROBE_CACHE_TTL_SECONDS,
    EXPLICIT_SONG_REQUEST_RE,
    LAST_USED_PERSIST_INTERVAL_SECONDS,
    MAX_BACKING_GAIN_DB,
    MAX_FULL_SLICE_DURATION_SECONDS,
    MAX_FULL_SONG_BYTES,
    MAX_FULL_SONG_DURATION_MS,
    MAX_LEARN_UPLOAD_BYTES,
    MAX_PROMPT_SONGS,
    MAX_REF_VOICE_UPLOAD_BYTES,
    MAX_REVIEW_NOTE_LEN,
    MAX_SECTION_NAME_CHARS,
    MAX_SLICE_DURATION_SECONDS,
    MAX_SONG_DURATION_SECONDS,
    MAX_SONG_LIBRARY_BYTES,
    MAX_SONG_PITCH,
    MAX_SONG_SECTIONS,
    MAX_SONG_TAKES,
    MAX_SONG_TITLE_LEN,
    MAX_SONG_UPLOAD_BYTES,
    MAX_SONGS,
    MAX_STORED_SONG_BYTES,
    MIME_BY_SONG_EXTENSION,
    MIN_BACKING_GAIN_DB,
    MIN_SECTION_SPAN_SECONDS,
    MIN_SONG_DURATION_MS,
    MIN_SONG_PITCH,
    NATURAL_SONG_CUE_RE,
    RVC_COVER_ALLOWED_GPUS,
    RVC_COVER_DEFAULT_GPU,
    RVC_COVER_FALLBACK_GPUS,
    RVC_COVER_TIMEOUT_SECONDS,
    RVC_DEFAULT_INDEX_RATE,
    RVC_DEFAULT_PARAMS,
    RVC_DEFAULT_PROTECT,
    RVC_DEFAULT_SKIP_BACKING,
    RVC_DEFAULT_SKIP_DEREVERB,
    RVC_DEFAULT_VOLUME_ENVELOPE,
    RVC_TRAIN_ALLOWED_GPUS,
    RVC_TRAIN_DEFAULT_GPU,
    RVC_TRAIN_FALLBACK_GPUS,
    RVC_TRAIN_TIMEOUT_SECONDS,
    SCHEMA,
    SINGLE_COVER_ENGINES,
    SONG_FINDER_FETCH_ACTION,
    SONG_FINDER_MAX_AUDIO_BYTES,
    SONG_FINDER_PLUGIN_ID,
    SONG_FINDER_SEARCH_ACTION,
    SONG_FINDER_SEARCH_TIMEOUT_SECONDS,
    SONG_FINDER_TIMEOUT_SECONDS,
    SONG_FINDER_VALID_STRATEGIES,
    SONG_ID_RE,
    TAKE_KEY_RE,
    CoverEngine,
    RvcCoverJobPayload,
    RvcTrainJobPayload,
    _accepts_kwarg,
    _ext_from_filename,
    _is_allowed_song_title_char,
    _reject_bool_num,
    _safe_learn_upload_name,
    _sanitize_drive_id,
    _sanitize_inbox_filename,
    _sanitize_ref_voice,
    _sha256_hex,
    _take_is_playable,
    explicit_song_request,
    format_public_song,
    format_public_take,
    format_section_compact,
    format_timestamp_mmss,
    hydrate_song_row,
    is_valid_song_entry,
    is_valid_song_title,
    match_song_section,
    natural_song_cue,
    normalize_cover_engine,
    normalize_song_sections,
    normalize_song_source_candidate,
    normalize_song_takes,
    normalize_take_key,
    parse_learn_song_params,
    parse_learn_song_source,
    parse_sing_segment,
    resolve_active_drive_full_id,
    sanitize_acoustic_metrics,
    sanitize_audition_meta,
    sanitize_review_note,
    validate_clip_window,
    validate_colab_cover_inputs,
    validate_rvc_cover_payload,
    validate_rvc_train_payload,
    validate_song_meta,
    validate_song_pitch,
    validate_song_title,
)
from .sqlite_ddl import exec_ddl_statements

log = logging.getLogger("hakimi")

__all__ = [
    "ALLOWED_SONG_EXTENSIONS",
    "ALLOWED_SONG_MIMES",
    "ALLOWED_SONG_TITLE_PUNCT",
    "AUDITION_STATUSES",
    "AVAILABLE_COVER_ENGINES",
    "CACHE_EVICT_INTERVAL_SECONDS",
    "CoverEngine",
    "DEFAULT_BACKING_GAIN_DB",
    "DEFAULT_COVER_ENGINE",
    "DEFAULT_FULL_SONG_CACHE_MAX_BYTES",
    "DEFAULT_SONG_CACHE_MAX_BYTES",
    "DRIVE_PROBE_CACHE_TTL_SECONDS",
    "EXPLICIT_SONG_REQUEST_RE",
    "LAST_USED_PERSIST_INTERVAL_SECONDS",
    "MAX_BACKING_GAIN_DB",
    "MAX_FULL_SLICE_DURATION_SECONDS",
    "MAX_FULL_SONG_BYTES",
    "MAX_FULL_SONG_DURATION_MS",
    "MAX_LEARN_UPLOAD_BYTES",
    "MAX_PROMPT_SONGS",
    "MAX_REF_VOICE_UPLOAD_BYTES",
    "MAX_REVIEW_NOTE_LEN",
    "MAX_SECTION_NAME_CHARS",
    "MAX_SLICE_DURATION_SECONDS",
    "MAX_SONG_DURATION_SECONDS",
    "MAX_SONG_LIBRARY_BYTES",
    "MAX_SONG_PITCH",
    "MAX_SONG_SECTIONS",
    "MAX_SONG_TAKES",
    "MAX_SONG_TITLE_LEN",
    "MAX_SONG_UPLOAD_BYTES",
    "MAX_SONGS",
    "MAX_STORED_SONG_BYTES",
    "NATURAL_SONG_CUE_RE",
    "MIME_BY_SONG_EXTENSION",
    "MIN_BACKING_GAIN_DB",
    "MIN_SECTION_SPAN_SECONDS",
    "MIN_SONG_DURATION_MS",
    "MIN_SONG_PITCH",
    "NormalizedSong",
    "RVC_COVER_ALLOWED_GPUS",
    "RVC_COVER_DEFAULT_GPU",
    "RVC_COVER_FALLBACK_GPUS",
    "RVC_COVER_TIMEOUT_SECONDS",
    "RVC_DEFAULT_INDEX_RATE",
    "RVC_DEFAULT_PARAMS",
    "RVC_DEFAULT_PROTECT",
    "RVC_DEFAULT_SKIP_BACKING",
    "RVC_DEFAULT_SKIP_DEREVERB",
    "RVC_DEFAULT_VOLUME_ENVELOPE",
    "RVC_TRAIN_ALLOWED_GPUS",
    "RVC_TRAIN_DEFAULT_GPU",
    "RVC_TRAIN_FALLBACK_GPUS",
    "RVC_TRAIN_TIMEOUT_SECONDS",
    "RvcCoverJobPayload",
    "RvcTrainJobPayload",
    "SCHEMA",
    "SINGLE_COVER_ENGINES",
    "SONG_FINDER_FETCH_ACTION",
    "SONG_FINDER_MAX_AUDIO_BYTES",
    "SONG_FINDER_PLUGIN_ID",
    "SONG_FINDER_SEARCH_ACTION",
    "SONG_FINDER_SEARCH_TIMEOUT_SECONDS",
    "SONG_FINDER_TIMEOUT_SECONDS",
    "SONG_FINDER_VALID_STRATEGIES",
    "SONG_ID_RE",
    "SongLibrary",
    "TAKE_KEY_RE",
    "_ACOUSTIC_KEY_RE",
    "_DRIVE_FILE_ID_RE",
    "_INBOX_STREAM_CHUNK_BYTES",
    "_INBOX_STREAM_THRESHOLD_BYTES",
    "_MIGRATION_COLUMNS",
    "_MODEL_NAME_RE",
    "_SAFE_INBOX_FILENAME_RE",
    "_SHA256_RE",
    "_SONG_FINDER_CANDIDATE_ID_RE",
    "_SONG_FINDER_UNAVAILABLE_ERRORS",
    "_TAKE_PREVIEW_CACHE_MAX_BYTES",
    "_TAKE_PREVIEW_CACHE_MAX_ITEMS",
    "_accepts_kwarg",
    "_ext_from_filename",
    "_is_allowed_song_title_char",
    "_is_valid_mp3_bytes",
    "_reject_bool_num",
    "_run_subprocess",
    "_safe_learn_upload_name",
    "_sanitize_drive_id",
    "_sanitize_inbox_filename",
    "_sanitize_ref_voice",
    "_sha256_hex",
    "_take_is_playable",
    "explicit_song_request",
    "format_section_compact",
    "format_timestamp_mmss",
    "is_valid_song_title",
    "match_song_section",
    "natural_song_cue",
    "normalize_cover_engine",
    "normalize_song_audio",
    "normalize_song_sections",
    "normalize_song_source_candidate",
    "normalize_song_takes",
    "normalize_take_key",
    "parse_sing_segment",
    "probe_audio_duration_ms",
    "resolve_active_drive_full_id",
    "sanitize_acoustic_metrics",
    "sanitize_audition_meta",
    "sanitize_review_note",
    "slice_song_clip",
    "transcode_mp3_to_ogg_opus",
    "validate_clip_window",
    "validate_rvc_cover_payload",
    "validate_rvc_train_payload",
    "validate_song_meta",
    "validate_song_pitch",
    "validate_song_title",
]


class SongLibrary:
    """Cover songbook backed by SQLite metadata, Google Drive storage, and a bounded local cache."""

    def __init__(
        self,
        store,
        *,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        compute: Any | None = None,
        drive: Any | None = None,
        settings: Any | None = None,
        plugin_bus: Any | None = None,
        song_finder_remote_only: bool | None = None,
    ) -> None:
        self.store = store
        self.settings = settings if settings is not None else getattr(store, "s", None)
        data_dir = Path(getattr(self.settings, "data_dir", None) or store.s.data_dir)
        self.root = data_dir / "songs"
        self.full_cache_root = self.root / "full_cache"
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self.compute = compute
        self.drive = drive
        self.plugin_bus = plugin_bus
        self._song_finder_remote_only_override = song_finder_remote_only
        self.lock = asyncio.Lock()
        self.init_lock = asyncio.Lock()
        self.decode_slots = asyncio.Semaphore(1)
        self.initialized = False
        self._entries: dict[str, dict[str, Any]] = {}
        self._download_locks: dict[str, asyncio.Lock] = {}
        self._full_download_locks: dict[str, asyncio.Lock] = {}
        self._full_cache_access: dict[str, int] = {}
        self._full_cache_seq: int = 0
        self._full_cache_sizes: dict[str, int] = {}
        self._take_preview_cache: OrderedDict[tuple[str, str, str], bytes] = OrderedDict()
        self._take_preview_cache_bytes: int = 0
        self.titles: tuple[str, ...] = ()
        self._probe_cache: dict[str, tuple[float, tuple[Any, ...], Any]] = {}
        self._probe_cache_gen: dict[str, int] = {"storage": 0, "inbox": 0, "voices": 0}
        self._probe_cache_locks: dict[str, asyncio.Lock] = {
            "storage": asyncio.Lock(),
            "inbox": asyncio.Lock(),
            "voices": asyncio.Lock(),
        }
        self._probe_cache_ttl_seconds: float = DRIVE_PROBE_CACHE_TTL_SECONDS

    # ------------------------------------------------------------------
    # Remote Drive & song_finder bridge delegates
    # ------------------------------------------------------------------

    def _probe_cache_context(self) -> tuple[Any, ...]:
        return _remote.probe_cache_context(self)

    def invalidate_drive_probe_cache(self, *keys: str) -> None:
        """Immediately invalidate cached Drive probe snapshots (`storage`, `inbox`, `voices`)."""
        targets = keys if keys else ("storage", "inbox", "voices")
        for key in targets:
            self._probe_cache.pop(key, None)
            if key in self._probe_cache_gen:
                self._probe_cache_gen[key] += 1

    def _compute_configured(self) -> bool:
        if self.compute is None:
            return False
        fn = getattr(self.compute, "configured", None)
        return bool(fn()) if callable(fn) else True

    def _drive_configured(self) -> bool:
        if self.drive is None:
            return False
        fn = getattr(self.drive, "configured", None)
        return bool(fn()) if callable(fn) else True

    def _use_direct_drive(self, legacy_compute_attr: str) -> bool:
        if self.drive is None:
            return False
        if self._drive_configured():
            return True
        return not callable(getattr(self.compute, legacy_compute_attr, None))

    def _can_download_drive_song(self) -> bool:
        if self.drive is not None:
            return True
        return self._compute_configured() and callable(
            getattr(self.compute, "download_drive_song", None)
        )

    async def _upload_inbox_bytes(
        self, filename: str, raw: bytes | bytearray | memoryview, *, mime_type: str
    ) -> dict[str, Any]:
        return await _remote.upload_inbox_bytes(
            self,
            filename,
            raw,
            mime_type=mime_type,
            stream_threshold_bytes=_INBOX_STREAM_THRESHOLD_BYTES,
        )

    async def _download_drive_song(self, file_id: str, *, max_bytes: int | None = None) -> bytes:
        return await _remote.download_drive_song(self, file_id, max_bytes=max_bytes)

    async def list_inbox(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """List pending original tracks in `Hakimi_Songs/inbox/` directly via SongDriveStore."""
        return await _remote.list_inbox(self, force_refresh=force_refresh)

    async def upload_inbox_stream(
        self,
        filename: str,
        stream: AsyncIterator[bytes],
        *,
        mime_type: str = "application/octet-stream",
        content_length: int | None = None,
        max_bytes: int = MAX_LEARN_UPLOAD_BYTES,
    ) -> dict[str, Any]:
        """Stream an original track into `Hakimi_Songs/inbox/` directly via SongDriveStore."""
        return await _remote.upload_inbox_stream(
            self,
            filename,
            stream,
            mime_type=mime_type,
            content_length=content_length,
            max_bytes=max_bytes,
        )

    async def list_voices(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """List Zero-shot reference voice audio files and RVC models in `Hakimi_Songs/models/`."""
        return await _remote.list_voices(self, force_refresh=force_refresh)

    async def upload_ref_voice_stream(
        self,
        filename: str,
        stream: AsyncIterator[bytes],
        *,
        mime_type: str = "application/octet-stream",
        content_length: int | None = None,
        max_bytes: int = MAX_REF_VOICE_UPLOAD_BYTES,
    ) -> dict[str, Any]:
        """Stream a Zero-shot reference voice audio file into `Hakimi_Songs/models/` (<= 20 MiB)."""
        return await _remote.upload_ref_voice_stream(
            self,
            filename,
            stream,
            mime_type=mime_type,
            content_length=content_length,
            max_bytes=max_bytes,
        )

    @staticmethod
    def rvc_defaults() -> dict[str, Any]:
        """Return single-source universal RVC cover defaults."""
        return dict(RVC_DEFAULT_PARAMS)

    async def drive_storage_status(
        self, *, probe: bool = False, force_refresh: bool = False
    ) -> dict[str, Any]:
        """Return Drive storage configuration and resolved folder tree independent of Colab."""
        return await _remote.drive_storage_status(self, probe=probe, force_refresh=force_refresh)

    async def set_drive_folder_id(self, folder_id: str | None) -> dict[str, Any]:
        """Persist or reset the `Hakimi_Songs/` root folder ID override via SongDriveStore."""
        return await _remote.set_drive_folder_id(self, folder_id)

    def _song_finder_remote_only(self) -> bool:
        return _remote.song_finder_remote_only(self)

    def _song_finder_online(self) -> bool:
        return _remote.song_finder_online(self.plugin_bus)

    def song_finder_status(self) -> dict[str, Any]:
        """Return non-blocking song_finder status (region, provider order, cooldowns)."""
        return _remote.song_finder_status(self.plugin_bus, online=self._song_finder_online())

    async def search_remote_sources(
        self,
        query: str,
        *,
        title: str = "",
        artist: str = "",
        strategy: str = "auto",
        limit: int = 6,
    ) -> dict[str, Any]:
        """Search clean original candidates via isolated `song_finder.search` (0 Colab GPU)."""
        return await _remote.search_remote_sources(
            self, query, title=title, artist=artist, strategy=strategy, limit=limit
        )

    async def _fetch_remote_song_source(
        self,
        clean_title: str,
        clean_artist: str,
        *,
        query: str = "",
        candidate_id: str = "",
        strategy: str = "auto",
    ) -> tuple[bytes, str, str, str, dict[str, Any]]:
        return await _remote.fetch_remote_song_source(
            self,
            clean_title,
            clean_artist,
            query=query,
            candidate_id=candidate_id,
            strategy=strategy,
            max_learn_upload_bytes=MAX_LEARN_UPLOAD_BYTES,
        )

    async def fetch_remote_source_to_inbox(
        self,
        query: str = "",
        *,
        title: str = "",
        artist: str = "",
        candidate_id: str = "",
        strategy: str = "auto",
    ) -> dict[str, Any]:
        """Download a clean source via `song_finder` into Drive `inbox/` without Colab."""
        return await _remote.fetch_remote_source_to_inbox(
            self,
            query,
            title=title,
            artist=artist,
            candidate_id=candidate_id,
            strategy=strategy,
        )

    def learn_gpu_policy(self) -> dict[str, Any]:
        """Return the active GPU policy for `rvc_cover` learning jobs."""
        return _remote.learn_gpu_policy(self.compute)

    # ------------------------------------------------------------------
    # Local fd-safe storage & LRU cache management
    # ------------------------------------------------------------------

    @contextmanager
    def _directory(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o700)
            yield fd
        finally:
            os.close(fd)

    def _evict_take_preview_for_song(self, song_id: str) -> None:
        for key in [k for k in self._take_preview_cache if k[0] == song_id]:
            removed = self._take_preview_cache.pop(key, None)
            if removed is not None:
                self._take_preview_cache_bytes = max(
                    0, self._take_preview_cache_bytes - len(removed)
                )

    def _put_take_preview_cache(self, song_id: str, take_key: str, digest: str, raw: bytes) -> None:
        if not raw or len(raw) > _TAKE_PREVIEW_CACHE_MAX_BYTES:
            return
        cache_key = (song_id, take_key, digest)
        prev = self._take_preview_cache.pop(cache_key, None)
        if prev is not None:
            self._take_preview_cache_bytes = max(0, self._take_preview_cache_bytes - len(prev))
        self._take_preview_cache[cache_key] = raw
        self._take_preview_cache_bytes += len(raw)
        while (
            len(self._take_preview_cache) > _TAKE_PREVIEW_CACHE_MAX_ITEMS
            or self._take_preview_cache_bytes > _TAKE_PREVIEW_CACHE_MAX_BYTES
        ):
            _, evicted = self._take_preview_cache.popitem(last=False)
            self._take_preview_cache_bytes = max(0, self._take_preview_cache_bytes - len(evicted))

    def _cache_max_bytes(self) -> int:
        raw = getattr(self.settings, "song_cache_max_bytes", None)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
        return DEFAULT_SONG_CACHE_MAX_BYTES

    def _full_cache_max_bytes(self) -> int:
        raw = getattr(self.settings, "song_full_cache_max_bytes", None)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
        return DEFAULT_FULL_SONG_CACHE_MAX_BYTES

    @staticmethod
    def _full_cache_filename(song_id: str, drive_full_id: str) -> str:
        key_hash = hashlib.sha256(drive_full_id.encode("utf-8")).hexdigest()[:16]
        return f"{song_id}_{key_hash}.mp3"

    @contextmanager
    def _full_cache_directory(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.full_cache_root.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.full_cache_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o700)
            yield fd
        finally:
            os.close(fd)

    def _read_full_cache(self, cache_name: str) -> bytes:
        with self._full_cache_directory() as directory:
            fd = os.open(
                cache_name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_size <= 0
                    or info.st_size > MAX_FULL_SONG_BYTES
                ):
                    raise Rejected("song_full_unavailable")
                raw = source.read(MAX_FULL_SONG_BYTES + 1)
            try:
                os.utime(cache_name, None, dir_fd=directory)
            except OSError:
                pass
        if len(raw) != info.st_size or not _is_valid_mp3_bytes(raw):
            raise Rejected("song_full_unavailable")
        return raw

    def _write_full_cache_atomic(self, cache_name: str, raw: bytes) -> None:
        tmp_name = f".tmp-{uuid.uuid4().hex}"
        with self._full_cache_directory() as directory:
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(raw)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(tmp_name, cache_name, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            except BaseException:
                try:
                    os.unlink(tmp_name, dir_fd=directory)
                except FileNotFoundError:
                    pass
                raise

    def _unlink_full_cache(self, cache_name: str) -> bool:
        if not self.full_cache_root.exists():
            return False
        with self._full_cache_directory() as directory:
            try:
                os.unlink(cache_name, dir_fd=directory)
                os.fsync(directory)
                return True
            except FileNotFoundError:
                return False

    def _purge_full_cache_for_song_sync(self, song_id: str) -> list[str]:
        if not self.full_cache_root.exists():
            return []
        prefix = f"{song_id}_"
        removed: list[str] = []
        with self._full_cache_directory() as directory:
            for name in os.listdir(directory):
                if not name.startswith(prefix) or not name.endswith(".mp3"):
                    continue
                try:
                    os.unlink(name, dir_fd=directory)
                    removed.append(name)
                except FileNotFoundError:
                    pass
            if removed:
                os.fsync(directory)
        return removed

    def _scan_full_cache_sync(self) -> dict[str, int]:
        if not self.full_cache_root.exists():
            return {}
        sizes: dict[str, int] = {}
        with self._full_cache_directory() as directory:
            for name in os.listdir(directory):
                if not name.endswith(".mp3") or name.startswith("."):
                    continue
                try:
                    info = os.lstat(name, dir_fd=directory)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    sizes[name] = int(info.st_size)
        return sizes

    def _evict_full_cache_sync(
        self,
        limit: int,
        keep_names: set[str],
        access_order: dict[str, int],
    ) -> tuple[dict[str, int], list[str], int]:
        if not self.full_cache_root.exists():
            return {}, [], 0
        items: list[tuple[str, int, int]] = []
        with self._full_cache_directory() as directory:
            for name in os.listdir(directory):
                if not name.endswith(".mp3") or name.startswith("."):
                    continue
                try:
                    info = os.lstat(name, dir_fd=directory)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    items.append((name, int(info.st_size), int(info.st_mtime_ns)))

            total_bytes = sum(size for _, size, _ in items)
            evicted: list[str] = []
            freed_bytes = 0
            remaining: dict[str, int] = {name: size for name, size, _ in items}
            if total_bytes > limit:
                candidates = sorted(
                    (it for it in items if it[0] not in keep_names),
                    key=lambda it: (
                        1 if it[0] in access_order else 0,
                        access_order.get(it[0], 0),
                        it[2],
                        it[0],
                    ),
                )
                for name, size, _ in candidates:
                    if total_bytes <= limit:
                        break
                    try:
                        os.unlink(name, dir_fd=directory)
                        freed_bytes += size
                    except FileNotFoundError:
                        pass
                    remaining.pop(name, None)
                    evicted.append(name)
                    total_bytes -= size
                if evicted:
                    os.fsync(directory)
        return remaining, evicted, freed_bytes

    def _touch_full_cache_locked(self, cache_name: str, byte_size: int) -> None:
        self._full_cache_seq += 1
        self._full_cache_access[cache_name] = self._full_cache_seq
        self._full_cache_sizes[cache_name] = byte_size

    async def _evict_full_cache_locked(
        self,
        *,
        target_bytes: int | None = None,
        keep_names: set[str] | None = None,
    ) -> dict[str, Any]:
        limit = self._full_cache_max_bytes() if target_bytes is None else max(0, int(target_bytes))
        remaining, evicted, freed_bytes = await asyncio.to_thread(
            self._evict_full_cache_sync,
            limit,
            set(keep_names or ()),
            dict(self._full_cache_access),
        )
        self._full_cache_sizes = remaining
        for name in evicted:
            self._full_cache_access.pop(name, None)
        return {
            "evicted_count": len(evicted),
            "freed_bytes": freed_bytes,
            "full_cache_bytes": sum(remaining.values()),
            "full_cache_max_bytes": self._full_cache_max_bytes(),
        }

    async def _purge_full_cache_for_song_locked(self, song_id: str) -> None:
        removed = await asyncio.to_thread(self._purge_full_cache_for_song_sync, song_id)
        for name in removed:
            self._full_cache_access.pop(name, None)
            self._full_cache_sizes.pop(name, None)
        prefix = f"{song_id}:"
        for key in [k for k in self._full_download_locks if k.startswith(prefix)]:
            self._full_download_locks.pop(key, None)

    @staticmethod
    def _valid_entry(row: dict[str, Any]) -> bool:
        return is_valid_song_entry(row)

    def _read(self, entry: dict[str, Any]) -> bytes:
        with self._directory() as directory:
            fd = os.open(
                entry["filename"],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_size != entry["byte_size"]
                    or info.st_size > MAX_STORED_SONG_BYTES
                ):
                    raise Rejected("song_unavailable")
                raw = source.read(MAX_STORED_SONG_BYTES + 1)
        if len(raw) != entry["byte_size"] or hashlib.sha256(raw).hexdigest() != entry["digest"]:
            raise Rejected("song_unavailable")
        if not _is_valid_mp3_bytes(raw):
            raise Rejected("song_unavailable")
        return raw

    def _write(self, filename: str, raw: bytes) -> None:
        with self._directory() as directory:
            fd = os.open(
                filename,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(raw)
                    output.flush()
                    os.fsync(output.fileno())
                os.fsync(directory)
            except BaseException:
                os.unlink(filename, dir_fd=directory)
                raise

    def _write_atomic(self, filename: str, raw: bytes) -> None:
        tmp_name = f".tmp-{uuid.uuid4().hex}"
        with self._directory() as directory:
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(raw)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(tmp_name, filename, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            except BaseException:
                try:
                    os.unlink(tmp_name, dir_fd=directory)
                except FileNotFoundError:
                    pass
                raise

    def _unlink(self, filename: str) -> bool:
        with self._directory() as directory:
            try:
                os.unlink(filename, dir_fd=directory)
                os.fsync(directory)
                return True
            except FileNotFoundError:
                return False

    def _refresh_titles(self) -> None:
        self.titles = tuple(sorted(e["title"] for e in self._entries.values()))

    @staticmethod
    def _public_take(take: dict[str, Any], *, active_take: str) -> dict[str, Any]:
        return format_public_take(take, active_take=active_take)

    @classmethod
    def _public(cls, entry: dict[str, Any]) -> dict[str, Any]:
        return format_public_song(entry)

    def cache_stats(self) -> dict[str, Any]:
        """Return non-blocking in-memory statistics for Drive backup and local LRU cache."""
        drive_entries = [e for e in self._entries.values() if e.get("drive_chorus_id")]
        cached_drive = [e for e in drive_entries if e.get("cached_local")]
        return {
            "cache_bytes": sum(int(e["byte_size"]) for e in cached_drive),
            "cache_max_bytes": self._cache_max_bytes(),
            "cached_count": len(cached_drive),
            "full_cache_bytes": sum(self._full_cache_sizes.values()),
            "full_cache_max_bytes": self._full_cache_max_bytes(),
            "drive_backed_count": len(drive_entries),
            "drive_configured": self._drive_configured(),
            "colab_configured": self._compute_configured(),
            "song_finder_online": self._song_finder_online(),
            "song_finder": self.song_finder_status(),
        }

    async def _evict_cache_locked(
        self,
        *,
        target_bytes: int | None = None,
        keep_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        limit = self._cache_max_bytes() if target_bytes is None else max(0, int(target_bytes))
        drive_cached = [
            e for e in self._entries.values() if e.get("drive_chorus_id") and e.get("cached_local")
        ]
        cache_bytes = sum(int(e["byte_size"]) for e in drive_cached)
        evicted_count = 0
        freed_bytes = 0

        if cache_bytes > limit:
            candidates = sorted(
                (e for e in drive_cached if not keep_ids or e["id"] not in keep_ids),
                key=lambda e: (
                    float(e.get("last_used_at") or 0.0),
                    float(e.get("created") or 0.0),
                    e["id"],
                ),
            )
            for entry in candidates:
                if cache_bytes <= limit:
                    break
                removed = await asyncio.to_thread(self._unlink, entry["filename"])
                entry["cached_local"] = False
                size = int(entry["byte_size"])
                cache_bytes -= size
                evicted_count += 1
                if removed:
                    freed_bytes += size

        cached_count = sum(
            1 for e in self._entries.values() if e.get("drive_chorus_id") and e.get("cached_local")
        )
        return {
            "evicted_count": evicted_count,
            "freed_bytes": freed_bytes,
            "cache_bytes": cache_bytes,
            "cache_max_bytes": self._cache_max_bytes(),
            "cached_count": cached_count,
        }

    async def evict_cache(self, *, target_bytes: int | None = None) -> dict[str, Any]:
        """Evict least-recently-used local cache files for Drive-backed songs only."""
        if target_bytes is not None and (
            isinstance(target_bytes, bool) or not isinstance(target_bytes, int) or target_bytes < 0
        ):
            raise Rejected("invalid_admin_input")
        await self.initialize()
        async with self.lock:
            res = await self._evict_cache_locked(target_bytes=target_bytes)
        self.invalidate_drive_probe_cache("storage")
        return res

    async def run_cache_evictor(
        self, *, interval_seconds: float = CACHE_EVICT_INTERVAL_SECONDS
    ) -> None:
        """Periodically enforce the bounded local LRU cache without removing Drive songs."""
        while True:
            try:
                await self.evict_cache()
                async with self.lock:
                    await self._evict_full_cache_locked()
                await asyncio.sleep(interval_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("event=song_cache_evict_failed")
                await asyncio.sleep(interval_seconds)

    # ------------------------------------------------------------------
    # SQLite lifecycle, catalog queries, and mutations
    # ------------------------------------------------------------------

    async def _verify_entry_on_init(self, item: dict[str, Any]) -> bool:
        """Verify local cache file for a hydrated row; returns False if row should be pruned."""
        try:
            await asyncio.to_thread(self._read, item)
        except FileNotFoundError:
            if item["drive_chorus_id"]:
                item["cached_local"] = False
                return True
            return False
        except (OSError, Rejected):
            if item["drive_chorus_id"]:
                await asyncio.to_thread(self._unlink, item["filename"])
                item["cached_local"] = False
                return True
            return False
        item["cached_local"] = True
        return True

    async def initialize(self) -> None:
        async with self.init_lock:
            if self.initialized:
                return
            with self._directory():
                pass
            async with self.store.transaction():
                await exec_ddl_statements(self.store.db, SCHEMA)
                cols = {r["name"] for r in await self.store.all("PRAGMA table_info(song_library)")}
                for col_name, col_def in _MIGRATION_COLUMNS:
                    if col_name not in cols:
                        await self.store.db.execute(
                            f"ALTER TABLE song_library ADD COLUMN {col_name} {col_def}"
                        )
                rows = await self.store.all(
                    "SELECT * FROM song_library ORDER BY created ASC, title ASC LIMIT ?",
                    (MAX_SONGS + 5,),
                )
            valid: dict[str, dict[str, Any]] = {}
            stale_ids: list[str] = []
            for row in rows:
                item = hydrate_song_row(row)
                if not self._valid_entry(item):
                    if isinstance(item.get("id"), str):
                        stale_ids.append(item["id"])
                    continue
                if await self._verify_entry_on_init(item):
                    valid[item["id"]] = item
                else:
                    stale_ids.append(item["id"])
            if stale_ids:
                async with self.store.transaction():
                    for bad_id in stale_ids:
                        await self.store.db.execute(
                            "DELETE FROM song_library WHERE id=?", (bad_id,)
                        )
            self._entries = valid
            self._full_cache_sizes = await asyncio.to_thread(self._scan_full_cache_sync)
            self._refresh_titles()
            self.initialized = True

    def catalog_entries(self) -> list[dict[str, Any]]:
        """Return bounded songbook entries for model turn context."""
        items: list[dict[str, Any]] = []
        for entry in sorted(self._entries.values(), key=lambda e: e["title"]):
            row: dict[str, Any] = {
                "title": entry["title"],
                "duration_sec": round(entry["duration_ms"] / 1000.0, 1),
            }
            if entry["artist"]:
                row["artist"] = entry["artist"]
            if entry["tags"]:
                row["tags"] = entry["tags"]
            has_full = bool(resolve_active_drive_full_id(entry))
            if has_full:
                row["full_available"] = True
                full_dur_ms = int(entry.get("full_duration_ms") or 0)
                row["full_duration_sec"] = (
                    int(round(full_dur_ms / 1000.0)) if full_dur_ms > 0 else None
                )
            sections = entry.get("sections") if isinstance(entry.get("sections"), list) else []
            if sections:
                row["sections"] = [format_section_compact(sec) for sec in sections]
            items.append(row)
            if len(items) >= MAX_PROMPT_SONGS:
                break
        return items

    def has_switchable_takes(self) -> bool:
        """Return True if at least one loaded song has 2+ playable archived takes."""
        return any(
            sum(1 for t in (entry.get("takes") or []) if _take_is_playable(t)) >= 2
            for entry in self._entries.values()
        )

    def resolve_title(self, raw: str | None) -> str | None:
        """Resolve an input title strictly against loaded song titles."""
        if not isinstance(raw, str):
            return None
        cleaned = " ".join(clean_text(raw).split()).strip()
        if not cleaned:
            return None
        folded = cleaned.casefold()
        for title in self.titles:
            if title == cleaned or title.casefold() == folded:
                return title
        return None

    async def list(self) -> list[dict[str, Any]]:
        await self.initialize()
        async with self.lock:
            return [
                self._public(entry)
                for entry in sorted(
                    self._entries.values(),
                    key=lambda e: (-float(e["created"]), str(e["title"])),
                )
            ]

    async def get_entry_by_title(self, title: str) -> dict[str, Any] | None:
        """Return public metadata for a loaded song matching `title` (case-insensitive)."""
        await self.initialize()
        async with self.lock:
            canonical = self.resolve_title(title)
            if canonical is None:
                return None
            entry = next((e for e in self._entries.values() if e["title"] == canonical), None)
            return self._public(entry) if entry is not None else None

    async def _insert_entry_tx(self, entry: dict[str, Any]) -> None:
        takes_json = json.dumps(entry.get("takes") or [], ensure_ascii=False)
        meta_json = json.dumps(entry.get("audition_meta") or {}, ensure_ascii=False)
        sections_json = json.dumps(entry.get("sections") or [], ensure_ascii=False)
        full_duration_ms = max(0, int(entry.get("full_duration_ms") or 0))
        await self.store.db.execute(
            "INSERT INTO song_library ("
            "id, title, artist, tags, filename, mime_type, digest, byte_size, "
            "duration_ms, created, drive_chorus_id, drive_full_id, "
            "source_origin, last_used_at, active_engine, active_take, takes_json, "
            "audition_status, review_note, audition_meta_json, "
            "sections_json, full_duration_ms"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                entry["id"],
                entry["title"],
                entry["artist"],
                entry["tags"],
                entry["filename"],
                entry["mime_type"],
                entry["digest"],
                entry["byte_size"],
                entry["duration_ms"],
                entry["created"],
                entry["drive_chorus_id"],
                entry["drive_full_id"],
                entry["source_origin"],
                entry["last_used_at"],
                str(entry.get("active_engine") or ""),
                str(entry.get("active_take") or ""),
                takes_json,
                str(entry.get("audition_status") or "none"),
                str(entry.get("review_note") or ""),
                meta_json,
                sections_json,
                full_duration_ms,
            ),
        )

    async def upload(
        self,
        title: str,
        raw: bytes,
        *,
        artist: str = "",
        tags: str = "",
        filename: str = "",
        start_sec: float = 0.0,
        duration_sec: float = MAX_SONG_DURATION_SECONDS,
    ) -> dict[str, Any]:
        clean_title = validate_song_title(title)
        clean_artist = validate_song_meta(artist, max_len=40)
        clean_tags = validate_song_meta(tags, max_len=80)
        validate_clip_window(start_sec, duration_sec)
        ext_hint = _ext_from_filename(filename)

        await self.initialize()
        async with self.lock:
            if any(e["title"].casefold() == clean_title.casefold() for e in self._entries.values()):
                raise Rejected("song_title_exists")
            if len(self._entries) >= MAX_SONGS:
                raise Rejected("song_library_full")

        async with self.decode_slots:
            normalized = await normalize_song_audio(
                raw,
                ext_hint=ext_hint,
                start_sec=start_sec,
                duration_sec=duration_sec,
                ffmpeg_bin=self.ffmpeg_bin,
                ffprobe_bin=self.ffprobe_bin,
            )

        async with self.lock:
            if any(e["title"].casefold() == clean_title.casefold() for e in self._entries.values()):
                raise Rejected("song_title_exists")
            if any(e["digest"] == normalized.digest for e in self._entries.values()):
                raise Rejected("song_already_exists")
            total_bytes = sum(int(e["byte_size"]) for e in self._entries.values())
            if (
                len(self._entries) >= MAX_SONGS
                or total_bytes + len(normalized.data) > MAX_SONG_LIBRARY_BYTES
            ):
                raise Rejected("song_library_full")

            song_id = uuid.uuid4().hex
            stored_filename = f"{song_id}.mp3"
            now = time.time()
            entry: dict[str, Any] = {
                "id": song_id,
                "title": clean_title,
                "artist": clean_artist,
                "tags": clean_tags,
                "filename": stored_filename,
                "mime_type": normalized.mime_type,
                "digest": normalized.digest,
                "byte_size": len(normalized.data),
                "duration_ms": normalized.duration_ms,
                "created": now,
                "drive_chorus_id": "",
                "drive_full_id": "",
                "source_origin": "local",
                "last_used_at": now,
                "_last_used_persisted_at": now,
                "cached_local": True,
                "active_engine": "local",
                "active_take": "",
                "takes": [],
                "audition_status": "none",
                "review_note": "",
                "audition_meta": {},
                "sections": [],
                "full_duration_ms": 0,
            }
            await asyncio.to_thread(self._write, stored_filename, normalized.data)
            try:
                async with self.store.transaction():
                    await self._insert_entry_tx(entry)
            except BaseException:
                await asyncio.to_thread(self._unlink, stored_filename)
                raise
            self._entries[song_id] = entry
            self._refresh_titles()
            self.invalidate_drive_probe_cache("storage")
            return self._public(entry)

    async def register_colab_cover(
        self,
        *,
        title: str,
        artist: str = "",
        tags: str = "",
        digest: str,
        byte_size: int,
        duration_ms: int,
        drive_chorus_id: str,
        drive_full_id: str = "",
        chorus_bytes: bytes | None = None,
        replace: bool = True,
        active_engine: str = "",
        active_take: str = "",
        takes: list[dict[str, Any]] | None = None,
        audition_status: str = "none",
        review_note: str = "",
        audition_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register or replace a Drive-backed Colab SVC/RVC cover in the songbook."""
        v = validate_colab_cover_inputs(
            title=title,
            artist=artist,
            tags=tags,
            digest=digest,
            byte_size=byte_size,
            duration_ms=duration_ms,
            drive_chorus_id=drive_chorus_id,
            drive_full_id=drive_full_id,
            chorus_bytes=chorus_bytes,
            active_engine=active_engine,
            active_take=active_take,
            takes=takes,
            audition_status=audition_status,
            review_note=review_note,
            audition_meta=audition_meta,
            is_valid_mp3=_is_valid_mp3_bytes,
        )

        await self.initialize()
        async with self.lock:
            folded = v.title.casefold()
            existing = next(
                (e for e in self._entries.values() if e["title"].casefold() == folded),
                None,
            )
            if existing is not None and not replace:
                raise Rejected("song_title_exists")
            if any(e["digest"] == v.digest and e is not existing for e in self._entries.values()):
                raise Rejected("song_already_exists")
            if existing is None and len(self._entries) >= MAX_SONGS:
                raise Rejected("song_library_full")

            song_id = uuid.uuid4().hex
            stored_filename = f"{song_id}.mp3"
            now = time.time()
            entry: dict[str, Any] = {
                "id": song_id,
                "title": v.title,
                "artist": v.artist,
                "tags": v.tags,
                "filename": stored_filename,
                "mime_type": "audio/mpeg",
                "digest": v.digest,
                "byte_size": v.byte_size,
                "duration_ms": v.duration_ms,
                "created": now,
                "drive_chorus_id": v.drive_chorus_id,
                "drive_full_id": v.drive_full_id,
                "source_origin": "colab",
                "last_used_at": now if v.chorus_bytes is not None else 0.0,
                "_last_used_persisted_at": now if v.chorus_bytes is not None else 0.0,
                "cached_local": v.chorus_bytes is not None,
                "active_engine": v.active_engine,
                "active_take": v.active_take,
                "takes": v.takes,
                "audition_status": v.audition_status,
                "review_note": v.review_note,
                "audition_meta": v.audition_meta,
                "sections": [],
                "full_duration_ms": 0,
            }

            if v.chorus_bytes is not None:
                await asyncio.to_thread(self._write_atomic, stored_filename, v.chorus_bytes)

            try:
                async with self.store.transaction():
                    if existing is not None:
                        await self.store.db.execute(
                            "DELETE FROM song_library WHERE id=?", (existing["id"],)
                        )
                    await self._insert_entry_tx(entry)
            except BaseException:
                if v.chorus_bytes is not None:
                    await asyncio.to_thread(self._unlink, stored_filename)
                raise

            if existing is not None:
                self._entries.pop(existing["id"], None)
                self._download_locks.pop(existing["id"], None)
                self._evict_take_preview_for_song(existing["id"])
                await self._purge_full_cache_for_song_locked(existing["id"])
                await asyncio.to_thread(self._unlink, existing["filename"])

            self._entries[song_id] = entry
            self._refresh_titles()
            if v.chorus_bytes is not None:
                await self._evict_cache_locked(keep_ids={song_id})
            self.invalidate_drive_probe_cache("storage", "inbox")
            return self._public(entry)

    async def request_learn_song(
        self,
        title: str,
        *,
        artist: str = "",
        tags: str = "",
        pitch: int = 0,
        engine: str = DEFAULT_COVER_ENGINE,
        ref_voice: str = "",
        ref_audio_file_id: str = "",
        svc_steps: int | None = None,
        model_name: str = "hakimi",
        index_rate: float | None = None,
        protect: float | None = None,
        volume_envelope: float | None = None,
        audio_bytes: bytes | None = None,
        audio_filename: str = "",
        inbox_filename: str = "",
        inbox_file_id: str = "",
        candidate_id: str = "",
        auto_search: bool = True,
        backing_gain_db: float | None = None,
        skip_backing: bool | None = None,
        skip_dereverb: bool | None = None,
        gpu: str | None = None,
        requester: str = "owner",
    ) -> dict[str, Any]:
        """Submit an async Colab SVC/RVC cover job via upload, inbox, candidate, or search."""
        params = parse_learn_song_params(
            title=title,
            artist=artist,
            tags=tags,
            pitch=pitch,
            engine=engine,
            ref_voice=ref_voice,
            ref_audio_file_id=ref_audio_file_id,
            svc_steps=svc_steps,
            model_name=model_name,
            index_rate=index_rate,
            protect=protect,
            volume_envelope=volume_envelope,
            backing_gain_db=backing_gain_db,
            skip_backing=skip_backing,
            skip_dereverb=skip_dereverb,
            gpu=gpu,
        )
        clean_candidate = normalize_song_source_candidate(candidate_id)
        if not self._compute_configured():
            raise Rejected("colab_unconfigured")
        await self.initialize()

        source = parse_learn_song_source(
            clean_title=params.title,
            audio_bytes=audio_bytes,
            audio_filename=audio_filename,
            inbox_filename=inbox_filename,
            inbox_file_id=inbox_file_id,
            candidate_id=clean_candidate,
            auto_search=auto_search,
            max_learn_upload_bytes=MAX_LEARN_UPLOAD_BYTES,
        )
        payload = dict(params.payload)

        await _remote.resolve_learn_ref_voice(
            self,
            clean_engine=params.engine,
            ref_audio_file_id=params.ref_audio_file_id,
            ref_voice=params.ref_voice,
            payload=payload,
        )
        await _remote.prepare_learn_source(
            self,
            clean_title=params.title,
            clean_artist=params.artist,
            prepared_upload=source.prepared_upload,
            inbox_filename=source.inbox_filename,
            inbox_file_id=source.inbox_file_id,
            candidate_id=source.candidate_id,
            payload=payload,
        )

        submit_kwargs: dict[str, Any] = {"requester": requester}
        if params.gpu is not None or _accepts_kwarg(self.compute.submit_job, "gpu"):
            submit_kwargs["gpu"] = params.gpu
        job = await self.compute.submit_job("rvc_cover", payload, **submit_kwargs)
        self.invalidate_drive_probe_cache("storage", "inbox", "voices")
        if isinstance(job, dict) and "engine" not in job:
            return {**job, "engine": params.engine}
        return job

    # ------------------------------------------------------------------
    # Playback loading, take switching, delivery, and deletion
    # ------------------------------------------------------------------

    def _mark_used_locked(self, entry: dict[str, Any], now: float) -> float | None:
        entry["cached_local"] = True
        entry["last_used_at"] = now
        last_persisted = float(entry.get("_last_used_persisted_at") or 0.0)
        if last_persisted <= 0.0 or (now - last_persisted) >= LAST_USED_PERSIST_INTERVAL_SECONDS:
            entry["_last_used_persisted_at"] = now
            return now
        return None

    async def _persist_last_used(self, entry_id: str, now: float) -> None:
        async with self.store.transaction():
            await self.store.db.execute(
                "UPDATE song_library SET last_used_at=? WHERE id=?",
                (now, entry_id),
            )

    async def _try_read_cached_locked(
        self, entry_id: str
    ) -> tuple[bytes | None, dict[str, Any], float | None]:
        entry = self._entries.get(entry_id)
        if entry is None:
            raise Rejected("song_unavailable")
        try:
            raw = await asyncio.to_thread(self._read, entry)
        except (OSError, Rejected):
            entry["cached_local"] = False
            if not entry["drive_chorus_id"] or not self._can_download_drive_song():
                raise Rejected("song_unavailable") from None
            return None, dict(entry), None
        persist_ts = self._mark_used_locked(entry, time.time())
        return raw, dict(entry), persist_ts

    async def _load_entry_audio(self, entry_id: str) -> tuple[bytes, dict[str, Any]]:
        async with self.lock:
            raw, snapshot, persist_ts = await self._try_read_cached_locked(entry_id)
        if raw is not None:
            if persist_ts is not None:
                await self._persist_last_used(entry_id, persist_ts)
            return raw, snapshot

        dl_lock = self._download_locks.setdefault(entry_id, asyncio.Lock())
        async with dl_lock:
            async with self.lock:
                raw, snapshot, persist_ts = await self._try_read_cached_locked(entry_id)
                if raw is None:
                    drive_chorus_id = snapshot["drive_chorus_id"]
                    expected_digest = snapshot["digest"]
                    expected_size = int(snapshot["byte_size"])
                    filename = snapshot["filename"]
            if raw is not None:
                if persist_ts is not None:
                    await self._persist_last_used(entry_id, persist_ts)
                return raw, snapshot

            # Download from Google Drive outside self.lock.
            try:
                downloaded = await self._download_drive_song(drive_chorus_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                raise Rejected("song_unavailable") from None

            raw = await validate_downloaded_mp3(
                downloaded,
                expected_size=expected_size,
                expected_digest=expected_digest,
                error_code="song_unavailable",
            )

            async with self.lock:
                entry = self._entries.get(entry_id)
                if entry is None or entry["digest"] != expected_digest:
                    raise Rejected("song_unavailable")
                await asyncio.to_thread(self._write_atomic, filename, raw)
                persist_ts = self._mark_used_locked(entry, time.time())
                await self._evict_cache_locked(keep_ids={entry_id})
                snapshot = dict(entry)
            if persist_ts is not None:
                await self._persist_last_used(entry_id, persist_ts)
            return raw, snapshot

    async def audio_bytes(self, song_id: str) -> tuple[bytes, str]:
        await self.initialize()
        if not isinstance(song_id, str) or not SONG_ID_RE.fullmatch(song_id):
            raise Rejected("song_unavailable")
        raw, loaded = await self._load_entry_audio(song_id)
        return raw, loaded["mime_type"]

    async def take_audio_bytes(self, song_id: str, take_key: str) -> tuple[bytes, str]:
        """Load MP3 audio bytes for a specific archived candidate take without touching active."""
        await self.initialize()
        if not isinstance(song_id, str) or not SONG_ID_RE.fullmatch(song_id):
            raise Rejected("song_not_found")
        clean_key = normalize_take_key(take_key)
        async with self.lock:
            entry = self._entries.get(song_id)
            if entry is None:
                raise Rejected("song_not_found")
            takes = entry.get("takes") if isinstance(entry.get("takes"), list) else []
            target = next((t for t in takes if t["key"] == clean_key), None)
            if target is None:
                raise Rejected("song_take_not_found")
            is_active = bool(entry.get("active_take") and entry["active_take"] == target["key"])
            if not is_active:
                if not _take_is_playable(target) or not self._can_download_drive_song():
                    raise Rejected("song_take_unavailable")
                take_snapshot = dict(target)

        if is_active:
            try:
                return await self.audio_bytes(song_id)
            except Rejected:
                raise Rejected("song_take_unavailable") from None

        cache_key = (song_id, take_snapshot["key"], str(take_snapshot["digest"]))
        cached_raw = self._take_preview_cache.get(cache_key)
        if cached_raw is not None:
            self._take_preview_cache.move_to_end(cache_key)
            return cached_raw, "audio/mpeg"

        try:
            downloaded = await self._download_drive_song(take_snapshot["drive_chorus_id"])
        except asyncio.CancelledError:
            raise
        except Exception:
            raise Rejected("song_take_unavailable") from None

        raw = await validate_downloaded_mp3(
            downloaded,
            expected_size=int(take_snapshot["byte_size"]),
            expected_digest=str(take_snapshot["digest"]),
            error_code="song_take_unavailable",
        )
        self._put_take_preview_cache(
            song_id, take_snapshot["key"], str(take_snapshot["digest"]), raw
        )
        return raw, "audio/mpeg"

    def _find_entry_locked(self, song_id_or_title: str, *, by_title: bool) -> dict[str, Any]:
        if by_title:
            canonical = self.resolve_title(song_id_or_title)
            if canonical is None:
                raise Rejected("song_not_found")
            entry = next((e for e in self._entries.values() if e["title"] == canonical), None)
        else:
            if not isinstance(song_id_or_title, str) or not SONG_ID_RE.fullmatch(song_id_or_title):
                raise Rejected("song_not_found")
            entry = self._entries.get(song_id_or_title)
        if entry is None:
            raise Rejected("song_not_found")
        return entry

    async def switch_take(
        self,
        song_id_or_title: str,
        take_key: str,
        *,
        by_title: bool = False,
    ) -> dict[str, Any]:
        """Switch a song's active playable take to another archived candidate take."""
        await self.initialize()
        clean_key = normalize_take_key(take_key, allow_aliases=by_title)
        async with self.lock:
            entry = self._find_entry_locked(song_id_or_title, by_title=by_title)
            takes = entry.get("takes") if isinstance(entry.get("takes"), list) else []
            target = next((t for t in takes if t["key"] == clean_key), None)
            if target is None:
                by_engine = [t for t in takes if t["engine"] == clean_key]
                if len(by_engine) == 1:
                    target = by_engine[0]
            if target is None:
                raise Rejected("song_take_not_found")
            if not _take_is_playable(target):
                raise Rejected("song_take_unavailable")

            if entry.get("active_take") == target["key"] and entry["digest"] == target["digest"]:
                return self._public(entry)

            if any(
                e["digest"] == target["digest"] and e["id"] != entry["id"]
                for e in self._entries.values()
            ):
                raise Rejected("song_already_exists")

            new_meta = dict(entry.get("audition_meta") or {})
            new_meta["manual_override"] = True
            new_meta["switched_at"] = round(time.time(), 3)
            new_meta = sanitize_audition_meta(new_meta)
            meta_json = json.dumps(new_meta, ensure_ascii=False)
            new_audition_status = "manual"

            async with self.store.transaction():
                await self.store.db.execute(
                    "UPDATE song_library SET "
                    "digest=?, byte_size=?, duration_ms=?, drive_chorus_id=?, drive_full_id=?, "
                    "last_used_at=?, active_engine=?, active_take=?, audition_status=?, "
                    "audition_meta_json=? "
                    "WHERE id=?",
                    (
                        target["digest"],
                        int(target["byte_size"]),
                        int(target["duration_ms"]),
                        target["drive_chorus_id"],
                        target.get("drive_full_id", ""),
                        0.0,
                        target["engine"],
                        target["key"],
                        new_audition_status,
                        meta_json,
                        entry["id"],
                    ),
                )

            entry["digest"] = target["digest"]
            entry["byte_size"] = int(target["byte_size"])
            entry["duration_ms"] = int(target["duration_ms"])
            entry["drive_chorus_id"] = target["drive_chorus_id"]
            entry["drive_full_id"] = target.get("drive_full_id", "")
            entry["last_used_at"] = 0.0
            entry["_last_used_persisted_at"] = 0.0
            entry["cached_local"] = False
            entry["active_engine"] = target["engine"]
            entry["active_take"] = target["key"]
            entry["audition_status"] = new_audition_status
            entry["audition_meta"] = new_meta
            await asyncio.to_thread(self._unlink, entry["filename"])
            self.invalidate_drive_probe_cache("storage")
            return self._public(entry)

    async def _persist_full_duration_ms(self, song_id: str, duration_ms: int) -> None:
        async with self.store.transaction():
            await self.store.db.execute(
                "UPDATE song_library SET full_duration_ms=? WHERE id=?",
                (duration_ms, song_id),
            )

    async def _maybe_probe_and_persist_full_duration(
        self, song_id: str, raw: bytes, current_full_ms: int
    ) -> int:
        if current_full_ms > 0:
            return current_full_ms
        try:
            probed_ms = await probe_audio_duration_ms(
                raw, ext_hint="mp3", ffprobe_bin=self.ffprobe_bin
            )
        except asyncio.CancelledError:
            raise
        except Rejected:
            return 0
        if probed_ms <= 0:
            return 0
        async with self.lock:
            entry = self._entries.get(song_id)
            if entry is not None and int(entry.get("full_duration_ms") or 0) <= 0:
                await self._persist_full_duration_ms(song_id, probed_ms)
                entry["full_duration_ms"] = probed_ms
                return probed_ms
            if entry is not None:
                return int(entry.get("full_duration_ms") or 0)
        return probed_ms

    async def load_full_audio(self, song_id: str) -> tuple[bytes, dict[str, Any]]:
        """Load the full-length MP3 track via bounded `full_cache/` + singleflight Drive fetch."""
        await self.initialize()
        if not isinstance(song_id, str) or not SONG_ID_RE.fullmatch(song_id):
            raise Rejected("song_full_unavailable")

        async with self.lock:
            entry = self._entries.get(song_id)
            if entry is None:
                raise Rejected("song_full_unavailable")
            drive_full_id = resolve_active_drive_full_id(entry)
            if not drive_full_id:
                raise Rejected("song_full_unavailable")
            cache_name = self._full_cache_filename(song_id, drive_full_id)
            cached_raw: bytes | None = None
            try:
                cached_raw = await asyncio.to_thread(self._read_full_cache, cache_name)
            except (OSError, Rejected):
                cached_raw = None
            if cached_raw is not None:
                self._touch_full_cache_locked(cache_name, len(cached_raw))
                current_full_ms = int(entry.get("full_duration_ms") or 0)
                public_entry = self._public(entry)
            else:
                if not self._can_download_drive_song():
                    raise Rejected("song_full_unavailable")
                sf_key = f"{song_id}:{drive_full_id}"
                dl_lock = self._full_download_locks.setdefault(sf_key, asyncio.Lock())

        if cached_raw is not None:
            if current_full_ms <= 0:
                probed_ms = await self._maybe_probe_and_persist_full_duration(
                    song_id, cached_raw, current_full_ms
                )
                if probed_ms > 0:
                    async with self.lock:
                        cur = self._entries.get(song_id)
                        if cur is not None:
                            public_entry = self._public(cur)
                        else:
                            public_entry["full_duration_ms"] = probed_ms
            return cached_raw, public_entry

        async with dl_lock:
            async with self.lock:
                entry = self._entries.get(song_id)
                if entry is None:
                    raise Rejected("song_full_unavailable")
                cur_full_id = resolve_active_drive_full_id(entry)
                if cur_full_id != drive_full_id:
                    raise Rejected("song_full_unavailable")
                cached_raw = None
                try:
                    cached_raw = await asyncio.to_thread(self._read_full_cache, cache_name)
                except (OSError, Rejected):
                    cached_raw = None
                if cached_raw is not None:
                    self._touch_full_cache_locked(cache_name, len(cached_raw))
                    current_full_ms = int(entry.get("full_duration_ms") or 0)
                    public_entry = self._public(entry)

            if cached_raw is not None:
                if current_full_ms <= 0:
                    probed_ms = await self._maybe_probe_and_persist_full_duration(
                        song_id, cached_raw, current_full_ms
                    )
                    if probed_ms > 0:
                        async with self.lock:
                            cur = self._entries.get(song_id)
                            if cur is not None:
                                public_entry = self._public(cur)
                            else:
                                public_entry["full_duration_ms"] = probed_ms
                return cached_raw, public_entry

            # Download from Google Drive outside self.lock.
            try:
                downloaded = await self._download_drive_song(
                    drive_full_id, max_bytes=MAX_FULL_SONG_BYTES
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                raise Rejected("song_full_unavailable") from None

            if not isinstance(downloaded, (bytes, bytearray)):
                raise Rejected("song_full_unavailable")
            raw = downloaded if isinstance(downloaded, bytes) else bytes(downloaded)
            if not raw or len(raw) > MAX_FULL_SONG_BYTES or not _is_valid_mp3_bytes(raw):
                raise Rejected("song_full_unavailable")

            probed_ms = 0
            try:
                probed_ms = await probe_audio_duration_ms(
                    raw, ext_hint="mp3", ffprobe_bin=self.ffprobe_bin
                )
            except asyncio.CancelledError:
                raise
            except Rejected:
                probed_ms = 0

            async with self.lock:
                entry = self._entries.get(song_id)
                if entry is None or resolve_active_drive_full_id(entry) != drive_full_id:
                    raise Rejected("song_full_unavailable")
                await asyncio.to_thread(self._write_full_cache_atomic, cache_name, raw)
                self._touch_full_cache_locked(cache_name, len(raw))
                await self._evict_full_cache_locked(keep_names={cache_name})
                if probed_ms > 0 and int(entry.get("full_duration_ms") or 0) <= 0:
                    await self._persist_full_duration_ms(song_id, probed_ms)
                    entry["full_duration_ms"] = probed_ms
                public_entry = self._public(entry)
            return raw, public_entry

    async def update_sections(
        self,
        song_id: str,
        sections: list[dict[str, Any]],
        *,
        full_duration_ms: int | None = None,
    ) -> dict[str, Any]:
        """Validate and persist song section timestamp markers (+ optional full duration)."""
        await self.initialize()
        if not isinstance(song_id, str) or not SONG_ID_RE.fullmatch(song_id):
            raise Rejected("song_not_found")
        if not isinstance(sections, list):
            raise Rejected("invalid_song_sections")
        if full_duration_ms is not None and (
            isinstance(full_duration_ms, bool)
            or not isinstance(full_duration_ms, int)
            or full_duration_ms < 0
            or full_duration_ms > MAX_FULL_SONG_DURATION_MS
        ):
            raise Rejected("invalid_song_duration")

        async with self.lock:
            entry = self._entries.get(song_id)
            if entry is None:
                raise Rejected("song_not_found")
            effective_full_ms = (
                full_duration_ms
                if full_duration_ms is not None
                else int(entry.get("full_duration_ms") or 0)
            )
            max_dur_sec = (
                min(900.0, (effective_full_ms / 1000.0) + 1.0) if effective_full_ms > 0 else 900.0
            )
            normalized = normalize_song_sections(sections, max_duration_sec=max_dur_sec)
            if sections and not normalized:
                raise Rejected("invalid_song_sections")
            sections_json = json.dumps(normalized, ensure_ascii=False)
            async with self.store.transaction():
                if full_duration_ms is not None:
                    await self.store.db.execute(
                        "UPDATE song_library SET sections_json=?, full_duration_ms=? WHERE id=?",
                        (sections_json, full_duration_ms, song_id),
                    )
                else:
                    await self.store.db.execute(
                        "UPDATE song_library SET sections_json=? WHERE id=?",
                        (sections_json, song_id),
                    )
            entry["sections"] = normalized
            entry["sections_json"] = sections_json
            if full_duration_ms is not None:
                entry["full_duration_ms"] = full_duration_ms
            return self._public(entry)

    async def _deliver_chorus_clip(
        self, entry_id: str, *, preferred_fmt: str
    ) -> tuple[bytes, str, str, int, str]:
        mp3_raw, loaded = await self._load_entry_audio(entry_id)
        duration_ms = int(loaded["duration_ms"])
        canonical_title = str(loaded["title"])
        fmt = (preferred_fmt or "mp3").strip().lower()
        if fmt == "ogg_opus":
            async with self.decode_slots:
                ogg = await transcode_mp3_to_ogg_opus(mp3_raw, ffmpeg_bin=self.ffmpeg_bin)
            return ogg, "ogg_opus", "audio/ogg", duration_ms, canonical_title
        return mp3_raw, "mp3", "audio/mpeg", duration_ms, canonical_title

    async def load_for_delivery(
        self,
        title: str,
        *,
        preferred_fmt: str = "mp3",
        segment: str | None = None,
        allow_full: bool = False,
    ) -> tuple[bytes, str, str, int, str]:
        """Load song audio bytes (chorus, full track, or sliced section/range) for delivery."""
        await self.initialize()
        async with self.lock:
            canonical = self.resolve_title(title)
            if canonical is None:
                raise Rejected("song_unavailable")
            entry = next(
                (e for e in self._entries.values() if e["title"] == canonical),
                None,
            )
            if entry is None:
                raise Rejected("song_unavailable")
            entry_id = entry["id"]
            canonical_title = str(entry["title"])
            drive_full_id = resolve_active_drive_full_id(entry)

        parsed = parse_sing_segment(segment)
        kind = parsed["kind"]
        if kind == "chorus":
            return await self._deliver_chorus_clip(entry_id, preferred_fmt=preferred_fmt)

        if kind == "full":
            if not allow_full or not drive_full_id:
                return await self._deliver_chorus_clip(entry_id, preferred_fmt=preferred_fmt)
            try:
                full_mp3, full_entry = await self.load_full_audio(entry_id)
            except Rejected:
                return await self._deliver_chorus_clip(entry_id, preferred_fmt=preferred_fmt)
            full_dur_ms = int(full_entry.get("full_duration_ms") or 0)
            if full_dur_ms <= 0:
                full_dur_ms = await self._maybe_probe_and_persist_full_duration(
                    entry_id, full_mp3, full_dur_ms
                )
            if full_dur_ms <= 0:
                full_dur_ms = int(full_entry.get("duration_ms") or 0)
            return (
                full_mp3,
                "mp3",
                "audio/mpeg",
                full_dur_ms,
                f"{canonical_title}（完整版）",
            )

        # kind in {"range", "section"}
        if not drive_full_id:
            return await self._deliver_chorus_clip(entry_id, preferred_fmt=preferred_fmt)
        try:
            full_mp3, full_entry = await self.load_full_audio(entry_id)
        except Rejected:
            return await self._deliver_chorus_clip(entry_id, preferred_fmt=preferred_fmt)

        full_dur_ms = int(full_entry.get("full_duration_ms") or 0)
        if full_dur_ms <= 0:
            full_dur_ms = await self._maybe_probe_and_persist_full_duration(
                entry_id, full_mp3, full_dur_ms
            )
        total_sec = (full_dur_ms / 1000.0) if full_dur_ms > 0 else None
        max_slice = MAX_FULL_SLICE_DURATION_SECONDS if allow_full else MAX_SLICE_DURATION_SECONDS

        start_sec: float
        dur: float
        label: str
        if kind == "section":
            query = str(parsed.get("query") or "").strip()
            sections = (
                full_entry.get("sections") if isinstance(full_entry.get("sections"), list) else []
            )
            matched = match_song_section(sections, query)
            if matched is not None:
                start_sec = float(matched["start_sec"])
                dur = min(float(matched["end_sec"]) - start_sec, max_slice)
                label = str(matched["name"])
            else:
                q_low = query.casefold()
                if q_low in {"开头", "intro", "主歌", "verse", "前奏"}:
                    start_sec = 0.0
                    dur = min(50.0, max_slice)
                    label = query
                elif q_low in {"尾声", "outro", "结尾"}:
                    if total_sec is None or total_sec < MIN_SECTION_SPAN_SECONDS:
                        return await self._deliver_chorus_clip(
                            entry_id, preferred_fmt=preferred_fmt
                        )
                    dur = min(50.0, max_slice, total_sec)
                    start_sec = max(0.0, total_sec - dur)
                    label = query
                else:
                    return await self._deliver_chorus_clip(entry_id, preferred_fmt=preferred_fmt)
        else:
            start_sec = float(parsed["start_sec"])
            req_end = parsed.get("end_sec")
            if req_end is not None:
                dur = min(float(req_end) - start_sec, max_slice)
            else:
                dur = min(50.0, max_slice)
            label = str(parsed.get("label") or format_timestamp_mmss(start_sec))

        if total_sec is not None:
            if start_sec >= total_sec - 1.0:
                return await self._deliver_chorus_clip(entry_id, preferred_fmt=preferred_fmt)
            remaining = total_sec - start_sec
            dur = min(dur, remaining, max_slice)

        if dur < MIN_SECTION_SPAN_SECONDS:
            return await self._deliver_chorus_clip(entry_id, preferred_fmt=preferred_fmt)

        if (
            kind == "range"
            and parsed.get("end_sec") is not None
            and dur < (float(parsed["end_sec"]) - start_sec) - 0.5
        ):
            label = f"{format_timestamp_mmss(start_sec)}-{format_timestamp_mmss(start_sec + dur)}"

        try:
            async with self.decode_slots:
                clip_mp3, clip_dur_ms = await slice_song_clip(
                    full_mp3,
                    start_sec=start_sec,
                    duration_sec=dur,
                    max_duration_sec=max_slice,
                    ffmpeg_bin=self.ffmpeg_bin,
                    ffprobe_bin=self.ffprobe_bin,
                )
        except Rejected:
            return await self._deliver_chorus_clip(entry_id, preferred_fmt=preferred_fmt)

        display_title = f"{canonical_title}（{label}）"
        fmt = (preferred_fmt or "mp3").strip().lower()
        if fmt == "ogg_opus":
            async with self.decode_slots:
                ogg = await transcode_mp3_to_ogg_opus(
                    clip_mp3,
                    ffmpeg_bin=self.ffmpeg_bin,
                    max_bytes=MAX_FULL_SONG_BYTES if allow_full else MAX_STORED_SONG_BYTES,
                )
            return ogg, "ogg_opus", "audio/ogg", clip_dur_ms, display_title
        return clip_mp3, "mp3", "audio/mpeg", clip_dur_ms, display_title

    async def delete(self, song_id: str) -> None:
        await self.initialize()
        if not isinstance(song_id, str) or not SONG_ID_RE.fullmatch(song_id):
            raise Rejected("song_not_found")
        async with self.lock:
            entry = self._entries.get(song_id)
            if entry is None:
                raise Rejected("song_not_found")
            async with self.store.transaction():
                await self.store.db.execute("DELETE FROM song_library WHERE id=?", (song_id,))
            del self._entries[song_id]
            self._download_locks.pop(song_id, None)
            self._evict_take_preview_for_song(song_id)
            await self._purge_full_cache_for_song_locked(song_id)
            self._refresh_titles()
            await asyncio.to_thread(self._unlink, entry["filename"])
            self.invalidate_drive_probe_cache("storage")
