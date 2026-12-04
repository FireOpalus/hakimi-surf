"""Audio inspection, ffmpeg normalization, and Opus transcoding helpers for songs."""

from __future__ import annotations

import asyncio
import hashlib
import math
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .security import Rejected
from .song_schemas import (
    ALLOWED_SONG_EXTENSIONS,
    MAX_FULL_SLICE_DURATION_SECONDS,
    MAX_FULL_SONG_BYTES,
    MAX_FULL_SONG_DURATION_MS,
    MAX_SLICE_DURATION_SECONDS,
    MAX_SONG_DURATION_SECONDS,
    MAX_SONG_UPLOAD_BYTES,
    MAX_STORED_SONG_BYTES,
    MIN_SECTION_SPAN_SECONDS,
    MIN_SONG_DURATION_MS,
    _sha256_hex,
    validate_clip_window,
)


def _is_valid_mp3_bytes(raw: bytes) -> bool:
    return raw.startswith(b"ID3") or (len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0)


async def validate_downloaded_mp3(
    downloaded: Any,
    *,
    expected_size: int,
    expected_digest: str,
    error_code: str,
) -> bytes:
    """Verify downloaded Drive MP3 bytes against expected size, header, and SHA-256."""
    if not isinstance(downloaded, (bytes, bytearray)):
        raise Rejected(error_code)
    raw = downloaded if isinstance(downloaded, bytes) else bytes(downloaded)
    if (
        not raw
        or len(raw) > MAX_STORED_SONG_BYTES
        or len(raw) != expected_size
        or not _is_valid_mp3_bytes(raw)
        or (await asyncio.to_thread(_sha256_hex, raw)) != expected_digest
    ):
        raise Rejected(error_code)
    return raw


async def _run_subprocess(
    cmd: list[str],
    *,
    timeout_sec: float,
    error_code: str,
) -> tuple[bytes, bytes]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        raise Rejected(error_code) from None

    try:
        async with asyncio.timeout(timeout_sec):
            stdout, stderr = await proc.communicate()
    except asyncio.CancelledError:
        proc.kill()
        await proc.wait()
        raise
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise Rejected(error_code) from None

    if proc.returncode != 0:
        raise Rejected(error_code)
    return stdout, stderr


@dataclass(frozen=True)
class NormalizedSong:
    data: bytes
    mime_type: str
    duration_ms: int
    digest: str


def _build_normalize_base_cmd(
    *,
    ffmpeg_bin: str,
    in_path: Path,
    start: float,
    dur: float,
) -> list[str]:
    base_cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y"]
    if start > 0.0:
        base_cmd.extend(["-ss", f"{start:.3f}"])
    base_cmd.extend(
        [
            "-i",
            str(in_path),
            "-t",
            f"{dur:.3f}",
            "-vn",
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
            "-ar",
            "44100",
        ]
    )
    return base_cmd


async def _probe_file_duration_ms(
    path: Path,
    *,
    ffprobe_bin: str,
    max_duration_ms: int = 60_000,
    timeout_sec: float = 10.0,
) -> int:
    probe_cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        "-protocol_whitelist",
        "file",
        str(path),
    ]
    probe_out, _ = await _run_subprocess(
        probe_cmd, timeout_sec=timeout_sec, error_code="invalid_song_audio"
    )
    try:
        probed_sec = float(probe_out.decode("utf-8", errors="ignore").strip())
    except ValueError:
        raise Rejected("invalid_song_audio") from None
    if not math.isfinite(probed_sec):
        raise Rejected("invalid_song_audio")
    duration_ms = int(round(probed_sec * 1000.0))
    if duration_ms < MIN_SONG_DURATION_MS or duration_ms > max_duration_ms:
        raise Rejected("invalid_song_duration")
    return duration_ms


async def _probe_duration_ms(out_path: Path, *, ffprobe_bin: str) -> int:
    return await _probe_file_duration_ms(out_path, ffprobe_bin=ffprobe_bin, max_duration_ms=60_000)


async def probe_audio_duration_ms(
    raw: bytes,
    *,
    ext_hint: str = "mp3",
    ffprobe_bin: str = "ffprobe",
    max_duration_ms: int = MAX_FULL_SONG_DURATION_MS,
) -> int:
    """Probe the duration in milliseconds of raw audio bytes via ffprobe in a temp dir."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise Rejected("invalid_song_audio")
    raw_bytes = bytes(raw)
    if len(raw_bytes) > MAX_SONG_UPLOAD_BYTES:
        raise Rejected("song_upload_too_large")
    if (
        isinstance(max_duration_ms, bool)
        or not isinstance(max_duration_ms, int)
        or max_duration_ms < MIN_SONG_DURATION_MS
    ):
        raise Rejected("invalid_song_duration")
    ext = ext_hint.strip().lower().lstrip(".") if isinstance(ext_hint, str) else "mp3"
    if ext not in ALLOWED_SONG_EXTENSIONS:
        ext = "mp3"
    with tempfile.TemporaryDirectory(prefix="hakimi-song-probe-") as tmpdir:
        in_path = Path(tmpdir) / f"input.{ext}"
        await asyncio.to_thread(in_path.write_bytes, raw_bytes)
        return await _probe_file_duration_ms(
            in_path,
            ffprobe_bin=ffprobe_bin,
            max_duration_ms=max_duration_ms,
            timeout_sec=15.0,
        )


async def slice_song_clip(
    raw: bytes,
    *,
    start_sec: float,
    duration_sec: float,
    max_duration_sec: float = MAX_SLICE_DURATION_SECONDS,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> tuple[bytes, int]:
    """Safely trim a raw MP3 segment with 15ms edge fades into a metadata-free 192k stereo MP3."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise Rejected("invalid_song_clip")
    raw_bytes = bytes(raw)
    if len(raw_bytes) > MAX_FULL_SONG_BYTES or not _is_valid_mp3_bytes(raw_bytes):
        raise Rejected("invalid_song_clip")

    if (
        isinstance(start_sec, bool)
        or isinstance(duration_sec, bool)
        or isinstance(max_duration_sec, bool)
    ):
        raise Rejected("invalid_song_clip")
    try:
        start = float(start_sec)
        dur = float(duration_sec)
        max_dur = float(max_duration_sec)
    except (TypeError, ValueError):
        raise Rejected("invalid_song_clip") from None
    if not (math.isfinite(start) and math.isfinite(dur) and math.isfinite(max_dur)):
        raise Rejected("invalid_song_clip")
    if max_dur < MIN_SECTION_SPAN_SECONDS or max_dur > MAX_FULL_SLICE_DURATION_SECONDS:
        raise Rejected("invalid_song_clip")
    if start < 0.0 or start > 900.0 or dur < MIN_SECTION_SPAN_SECONDS or dur > max_dur:
        raise Rejected("invalid_song_clip")

    with tempfile.TemporaryDirectory(prefix="hakimi-song-slice-") as tmpdir:
        tmp = Path(tmpdir)
        in_path = tmp / "input.mp3"
        out_path = tmp / "clip.mp3"
        await asyncio.to_thread(in_path.write_bytes, raw_bytes)

        try:
            in_duration_ms = await _probe_file_duration_ms(
                in_path,
                ffprobe_bin=ffprobe_bin,
                max_duration_ms=MAX_FULL_SONG_DURATION_MS,
                timeout_sec=15.0,
            )
        except Rejected:
            raise Rejected("invalid_song_clip") from None

        in_duration_sec = in_duration_ms / 1000.0
        if start >= in_duration_sec - 1.0:
            raise Rejected("invalid_song_clip")
        effective_dur = min(dur, in_duration_sec - start)
        if effective_dur < 1.0:
            raise Rejected("invalid_song_clip")

        fade_sec = 0.015
        fade_out_start = max(0.0, effective_dur - fade_sec)
        audio_filter = (
            f"afade=t=in:st=0:d={fade_sec:.3f},afade=t=out:st={fade_out_start:.3f}:d={fade_sec:.3f}"
        )
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{start:.3f}",
            "-protocol_whitelist",
            "file",
            "-i",
            str(in_path),
            "-t",
            f"{effective_dur:.3f}",
            "-vn",
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
            "-af",
            audio_filter,
            "-ar",
            "44100",
            "-ac",
            "2",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            str(out_path),
        ]
        await _run_subprocess(cmd, timeout_sec=45.0, error_code="invalid_song_clip")

        data = await asyncio.to_thread(out_path.read_bytes) if out_path.is_file() else b""
        if not data or len(data) > MAX_FULL_SONG_BYTES or not _is_valid_mp3_bytes(data):
            raise Rejected("invalid_song_clip")

        try:
            out_duration_ms = await _probe_file_duration_ms(
                out_path,
                ffprobe_bin=ffprobe_bin,
                max_duration_ms=int(math.ceil(max_dur * 1000.0)) + 2000,
                timeout_sec=10.0,
            )
        except Rejected:
            raise Rejected("invalid_song_clip") from None
        return data, out_duration_ms


async def normalize_song_audio(
    raw: bytes,
    *,
    ext_hint: str = "mp3",
    start_sec: float = 0.0,
    duration_sec: float = MAX_SONG_DURATION_SECONDS,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> NormalizedSong:
    """Trim and normalize uploaded audio into a bounded metadata-free MP3 file."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise Rejected("invalid_song_audio")
    raw_bytes = bytes(raw)
    if len(raw_bytes) > MAX_SONG_UPLOAD_BYTES:
        raise Rejected("song_upload_too_large")

    start, dur = validate_clip_window(start_sec, duration_sec)
    ext = ext_hint.strip().lower().lstrip(".")
    if ext not in ALLOWED_SONG_EXTENSIONS:
        ext = "mp3"

    with tempfile.TemporaryDirectory(prefix="hakimi-song-") as tmpdir:
        tmp = Path(tmpdir)
        in_path = tmp / f"input.{ext}"
        out_path = tmp / "out.mp3"
        await asyncio.to_thread(in_path.write_bytes, raw_bytes)

        base_cmd = _build_normalize_base_cmd(
            ffmpeg_bin=ffmpeg_bin, in_path=in_path, start=start, dur=dur
        )
        cmd_stereo = [*base_cmd, "-ac", "2", "-c:a", "libmp3lame", "-b:a", "128k", str(out_path)]
        await _run_subprocess(cmd_stereo, timeout_sec=45.0, error_code="invalid_song_audio")

        data = await asyncio.to_thread(out_path.read_bytes) if out_path.is_file() else b""
        if len(data) > MAX_STORED_SONG_BYTES:
            cmd_mono = [*base_cmd, "-ac", "1", "-c:a", "libmp3lame", "-b:a", "96k", str(out_path)]
            await _run_subprocess(cmd_mono, timeout_sec=45.0, error_code="invalid_song_audio")
            data = await asyncio.to_thread(out_path.read_bytes) if out_path.is_file() else b""
            if len(data) > MAX_STORED_SONG_BYTES:
                raise Rejected("song_payload_too_large")

        if not data or not _is_valid_mp3_bytes(data):
            raise Rejected("invalid_song_audio")

        duration_ms = await _probe_duration_ms(out_path, ffprobe_bin=ffprobe_bin)
        digest = hashlib.sha256(data).hexdigest()
        return NormalizedSong(
            data=data,
            mime_type="audio/mpeg",
            duration_ms=duration_ms,
            digest=digest,
        )


async def transcode_mp3_to_ogg_opus(
    mp3_bytes: bytes,
    *,
    ffmpeg_bin: str = "ffmpeg",
    max_bytes: int = MAX_STORED_SONG_BYTES,
) -> bytes:
    """Transcode normalized MP3 bytes into OGG Opus for non-QQ platforms."""
    if not isinstance(mp3_bytes, (bytes, bytearray)) or not mp3_bytes:
        raise Rejected("song_transcode_failed")
    raw = bytes(mp3_bytes)
    if len(raw) > max_bytes or not _is_valid_mp3_bytes(raw):
        raise Rejected("song_transcode_failed")

    with tempfile.TemporaryDirectory(prefix="hakimi-song-") as tmpdir:
        tmp = Path(tmpdir)
        in_path = tmp / "in.mp3"
        out_path = tmp / "out.ogg"
        await asyncio.to_thread(in_path.write_bytes, raw)
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(in_path),
            "-vn",
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
            "-ar",
            "48000",
            "-ac",
            "1",
            "-c:a",
            "libopus",
            "-b:a",
            "64k",
            "-f",
            "ogg",
            str(out_path),
        ]
        await _run_subprocess(cmd, timeout_sec=30.0, error_code="song_transcode_failed")
        ogg = await asyncio.to_thread(out_path.read_bytes) if out_path.is_file() else b""
        if not ogg or len(ogg) > max_bytes or not ogg.startswith(b"OggS"):
            raise Rejected("song_transcode_failed")
        return ogg
