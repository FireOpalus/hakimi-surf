"""Subprocess execution, bounded file I/O, and ffmpeg transcoding for song_finder."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .common import (
    _DOWNLOAD_WRITE_BUFFER_BYTES,
    DEFAULT_MAX_OUTPUT_BYTES,
    MAX_SOURCE_DURATION_SEC,
    MIN_DOWNLOAD_BYTES,
    MIN_SOURCE_DURATION_SEC,
    SongFinderError,
    _clean_subprocess_env,
    validate_output_format,
)


async def _run_exec(
    cmd: list[str],
    *,
    timeout_sec: float,
    error_code: str,
) -> tuple[int, bytes, bytes]:
    """Execute a subprocess using argv list only (never shell=True) with sanitized env."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_clean_subprocess_env(),
        )
    except OSError as exc:
        raise SongFinderError(error_code, f"exec failed: {type(exc).__name__}") from None

    try:
        async with asyncio.timeout(timeout_sec):
            stdout, stderr = await proc.communicate()
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise SongFinderError(error_code, "subprocess timed out") from None

    return int(proc.returncode or 0), stdout, stderr


def _find_yt_download_match(work_dir: Path, vid: str) -> tuple[Path, int] | None:
    matches = [
        p
        for p in sorted(work_dir.glob(f"yt_{vid}.*"))
        if p.is_file() and not p.name.endswith((".part", ".ytdl"))
    ]
    if not matches:
        return None
    chosen = matches[0]
    return chosen, chosen.stat().st_size


def _read_file_if_bounded(path: Path, *, min_bytes: int, max_bytes: int) -> bytes | None:
    if not path.is_file():
        return None
    size = path.stat().st_size
    if size < min_bytes:
        raise SongFinderError("transcode_failed", "output too small")
    if size > max_bytes:
        raise SongFinderError("download_too_large", "transcoded output exceeds max_bytes")
    data = path.read_bytes()
    if len(data) > max_bytes:
        raise SongFinderError("download_too_large", "transcoded output exceeds max_bytes")
    return data


async def transcode_clean_audio(
    input_path: Path,
    work_dir: Path,
    *,
    output_format: str = "m4a",
    min_duration_sec: float = float(MIN_SOURCE_DURATION_SEC),
    max_duration_sec: float = float(MAX_SOURCE_DURATION_SEC),
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    read_file: Callable[..., bytes | None] | None = None,
) -> tuple[bytes, float, str]:
    """Verify decoded duration and transcode into clean metadata-free audio within byte cap."""
    fmt = validate_output_format(output_format)
    if not await asyncio.to_thread(input_path.is_file):
        raise SongFinderError("transcode_failed", "downloaded input missing")

    probe_cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        "-i",
        str(input_path),
    ]
    rc_probe, out_probe, _ = await _run_exec(
        probe_cmd, timeout_sec=15.0, error_code="transcode_failed"
    )
    if rc_probe != 0:
        raise SongFinderError("transcode_failed", "ffprobe returned non-zero")
    try:
        probed_sec = float(out_probe.decode("utf-8", errors="ignore").strip())
    except ValueError:
        raise SongFinderError("transcode_failed", "unparseable ffprobe duration") from None
    if (
        not math.isfinite(probed_sec)
        or probed_sec < min_duration_sec
        or probed_sec > max_duration_sec
    ):
        raise SongFinderError("duration_out_of_range", f"duration={probed_sec}")

    out_path = work_dir / f"clean_output.{fmt}"
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-protocol_whitelist",
        "file",
        "-i",
        str(input_path),
        "-vn",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
    ]
    if fmt == "m4a":
        cmd.extend(["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_path)])
    elif fmt == "mp3":
        cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k", str(out_path)])
    else:
        cmd.extend(["-c:a", "flac", str(out_path)])

    rc_ff, _, _ = await _run_exec(cmd, timeout_sec=90.0, error_code="transcode_failed")
    if rc_ff != 0:
        raise SongFinderError("transcode_failed", "ffmpeg failed")

    # Release raw input from tmpfs immediately before buffering transcoded output into RAM.
    if input_path != out_path:
        await asyncio.to_thread(input_path.unlink, missing_ok=True)

    reader = read_file if read_file is not None else _read_file_if_bounded
    data = await asyncio.to_thread(
        reader,
        out_path,
        min_bytes=MIN_DOWNLOAD_BYTES,
        max_bytes=max_output_bytes,
    )
    if data is None:
        raise SongFinderError("transcode_failed", "ffmpeg failed")
    digest = hashlib.sha256(data).hexdigest()
    return data, probed_sec, digest


class _AsyncBufferedFileWriter:
    """Thread-safe buffered file writer offloading disk I/O off the asyncio event loop."""

    def __init__(self, path: Path, *, flush_bytes: int = _DOWNLOAD_WRITE_BUFFER_BYTES) -> None:
        self._path = path
        self._flush_bytes = max(4096, int(flush_bytes))
        self._lock = threading.Lock()
        self._fh: Any = None
        self._buf = bytearray()
        self._closed = False

    def _flush_locked(self, data: bytes) -> None:
        with self._lock:
            if self._closed or not data:
                return
            if self._fh is None:
                self._fh = self._path.open("wb")
            self._fh.write(data)

    def _close_locked(self, *, unlink: bool) -> None:
        with self._lock:
            self._closed = True
            if self._fh is not None:
                try:
                    self._fh.close()
                finally:
                    self._fh = None
            if unlink:
                self._path.unlink(missing_ok=True)

    async def write(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._buf.extend(chunk)
        if len(self._buf) >= self._flush_bytes:
            payload = bytes(self._buf)
            self._buf.clear()
            await asyncio.to_thread(self._flush_locked, payload)

    async def finish(self) -> None:
        if self._buf:
            payload = bytes(self._buf)
            self._buf.clear()
            await asyncio.to_thread(self._flush_locked, payload)
        await asyncio.to_thread(self._close_locked, unlink=False)

    async def abort(self) -> None:
        self._buf.clear()
        await asyncio.to_thread(self._close_locked, unlink=True)

    def abort_sync(self) -> None:
        self._buf.clear()
        self._close_locked(unlink=True)
