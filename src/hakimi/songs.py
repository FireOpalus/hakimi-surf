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
    DEFAULT_SONG_CACHE_MAX_BYTES,
    DRIVE_PROBE_CACHE_TTL_SECONDS,
    EXPLICIT_SONG_REQUEST_RE,
    LAST_USED_PERSIST_INTERVAL_SECONDS,
    MAX_BACKING_GAIN_DB,
    MAX_LEARN_UPLOAD_BYTES,
    MAX_PROMPT_SONGS,
    MAX_REF_VOICE_UPLOAD_BYTES,
    MAX_REVIEW_NOTE_LEN,
    MAX_SONG_DURATION_SECONDS,
    MAX_SONG_LIBRARY_BYTES,
    MAX_SONG_PITCH,
    MAX_SONG_TAKES,
    MAX_SONG_TITLE_LEN,
    MAX_SONG_UPLOAD_BYTES,
    MAX_SONGS,
    MAX_STORED_SONG_BYTES,
    MIME_BY_SONG_EXTENSION,
    MIN_BACKING_GAIN_DB,
    MIN_SONG_DURATION_MS,
    MIN_SONG_PITCH,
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
    hydrate_song_row,
    is_valid_song_entry,
    is_valid_song_title,
    normalize_cover_engine,
    normalize_song_takes,
    normalize_take_key,
    parse_learn_song_params,
    parse_learn_song_source,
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
    "DEFAULT_SONG_CACHE_MAX_BYTES",
    "DRIVE_PROBE_CACHE_TTL_SECONDS",
    "EXPLICIT_SONG_REQUEST_RE",
    "LAST_USED_PERSIST_INTERVAL_SECONDS",
    "MAX_BACKING_GAIN_DB",
    "MAX_LEARN_UPLOAD_BYTES",
    "MAX_PROMPT_SONGS",
    "MAX_REF_VOICE_UPLOAD_BYTES",
    "MAX_REVIEW_NOTE_LEN",
    "MAX_SONG_DURATION_SECONDS",
    "MAX_SONG_LIBRARY_BYTES",
    "MAX_SONG_PITCH",
    "MAX_SONG_TAKES",
    "MAX_SONG_TITLE_LEN",
    "MAX_SONG_UPLOAD_BYTES",
    "MAX_SONGS",
    "MAX_STORED_SONG_BYTES",
    "MIME_BY_SONG_EXTENSION",
    "MIN_BACKING_GAIN_DB",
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
    "is_valid_song_title",
    "normalize_cover_engine",
    "normalize_song_audio",
    "normalize_song_takes",
    "normalize_take_key",
    "sanitize_acoustic_metrics",
    "sanitize_audition_meta",
    "sanitize_review_note",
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

    async def _download_drive_song(self, file_id: str) -> bytes:
        return await _remote.download_drive_song(self, file_id)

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
        await self.store.db.execute(
            "INSERT INTO song_library ("
            "id, title, artist, tags, filename, mime_type, digest, byte_size, "
            "duration_ms, created, drive_chorus_id, drive_full_id, "
            "source_origin, last_used_at, active_engine, active_take, takes_json, "
            "audition_status, review_note, audition_meta_json"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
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
        auto_search: bool = True,
        backing_gain_db: float | None = None,
        skip_backing: bool | None = None,
        skip_dereverb: bool | None = None,
        gpu: str | None = None,
        requester: str = "owner",
    ) -> dict[str, Any]:
        """Submit an asynchronous Colab SVC/RVC cover job via upload, inbox, or auto-search."""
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
        if not self._compute_configured():
            raise Rejected("colab_unconfigured")
        await self.initialize()

        source = parse_learn_song_source(
            clean_title=params.title,
            audio_bytes=audio_bytes,
            audio_filename=audio_filename,
            inbox_filename=inbox_filename,
            inbox_file_id=inbox_file_id,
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

    async def load_for_delivery(
        self,
        title: str,
        *,
        preferred_fmt: str = "mp3",
    ) -> tuple[bytes, str, str, int, str]:
        """Load song audio bytes transcoded to the target platform format."""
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

        mp3_raw, loaded = await self._load_entry_audio(entry_id)
        duration_ms = int(loaded["duration_ms"])
        canonical_title = str(loaded["title"])

        fmt = (preferred_fmt or "mp3").strip().lower()
        if fmt == "ogg_opus":
            async with self.decode_slots:
                ogg = await transcode_mp3_to_ogg_opus(mp3_raw, ffmpeg_bin=self.ffmpeg_bin)
            return ogg, "ogg_opus", "audio/ogg", duration_ms, canonical_title
        return mp3_raw, "mp3", "audio/mpeg", duration_ms, canonical_title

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
            self._refresh_titles()
            await asyncio.to_thread(self._unlink, entry["filename"])
            self.invalidate_drive_probe_cache("storage")
