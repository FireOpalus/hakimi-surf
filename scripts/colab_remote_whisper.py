"""Remote Colab GPU Whisper transcription worker executed via `google-colab-cli`.

Designed to be self-contained (stdlib-only) and runnable both via:
  1) `colab exec --env HAKIMI_COLAB_ACTION=<action> ... -f scripts/colab_remote_whisper.py`
  2) Direct Python invocation with CLI subcommands (for local unit tests).

Security invariants:
- Strictly zero Bilibili cookies, credentials, or API calls.
- Only fetches transient staged audio from Google Drive `www.googleapis.com` using
  single-use ephemeral Bearer tokens delivered via `HAKIMI_SECRETS_FILE` (unlinked
  immediately on read), verifies SHA-256 integrity, and deletes staged audio after use.
- Decodes audio exclusively with `ffmpeg -protocol_whitelist file` (`shell=False`).
"""

from __future__ import annotations

import argparse
import email.utils
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_WHISPER_VENV = Path("/content/whisper-venv")
DEFAULT_SEP_VENV = Path("/content/sep-venv")
DEFAULT_SVC_VENV = Path("/content/svc-venv")
DEFAULT_RVC_VENV = Path("/content/rvc-venv")
WHISPER_SETUP_MARKER = Path("/content/.hakimi_whisper_setup_done")
DEFAULT_WORK_DIR = Path("/content/whisper_work")
DEFAULT_OUT_DIR = Path("/content/whisper_out")
DEFAULT_OUTPUT_JSON = DEFAULT_OUT_DIR / "transcript.json"

VALID_MODEL_SIZES: tuple[str, ...] = ("small", "medium", "large-v3-turbo")
VALID_LANGUAGES: tuple[str, ...] = ("auto", "zh", "en", "ja", "ko")
DEFAULT_MODEL_SIZE = "large-v3-turbo"
DEFAULT_LANGUAGE = "auto"

MAX_TRANSCRIPT_SEGMENTS = 1200
MAX_TRANSCRIPT_CHARS = 48_000
MAX_AUDIO_DOWNLOAD_BYTES = 100 * 1024 * 1024
_DRIVE_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
_DRIVE_MAX_RETRIES = 3
_DRIVE_RETRY_BASE_SEC = 0.5
_DRIVE_RETRY_MAX_SEC = 8.0

STATUS_PREFIX = "__HAKIMI_COLAB_STATUS__="
WHISPER_RESULT_PREFIX = "__HAKIMI_WHISPER_RESULT__="
DRIVE_DIRECT_ERROR_PREFIX = "__HAKIMI_DRIVE_DIRECT_ERROR__="

WHISPER_PIP_PACKAGES: tuple[str, ...] = (
    "faster-whisper>=1.1.0",
    "numpy<2.2",
    "nvidia-cublas-cu12",
    "nvidia-cudnn-cu12",
)

_OAUTH_TOKEN_RE = re.compile(r"(?:ya29\.[A-Za-z0-9._-]+|1//[A-Za-z0-9._-]+)")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")
_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_ACTIVE_SECRETS: set[str] = set()


def scrub_secrets(text: Any) -> str:
    """Redact active short-lived tokens and Google OAuth patterns from logs/errors."""
    out = str(text or "")
    out = _OAUTH_TOKEN_RE.sub("[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    for sec in sorted((s for s in _ACTIVE_SECRETS if len(s) >= 6), key=len, reverse=True):
        out = out.replace(sec, "[REDACTED]")
    return out


def log(msg: str) -> None:
    print(f"[hakimi-whisper] {scrub_secrets(msg)}", flush=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        raise urllib.error.HTTPError(req.full_url, code, "Redirects are forbidden", headers, fp)


_DRIVE_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _parse_retry_after_header(headers: Any) -> float | None:
    if not headers:
        return None
    raw = str(headers.get("Retry-After") or headers.get("retry-after") or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        if val >= 0.0:
            return min(30.0, val)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return max(0.0, min(30.0, delta))
    except Exception:
        return None


def _drive_urlopen(
    req: urllib.request.Request,
    *,
    timeout: float = 120.0,
    sleep_fn=time.sleep,
):
    parsed = urllib.parse.urlsplit(req.full_url)
    if parsed.scheme != "https" or parsed.netloc != "www.googleapis.com":
        raise ValueError("Disallowed Drive API endpoint")
    for attempt in range(_DRIVE_MAX_RETRIES + 1):
        try:
            return _DRIVE_OPENER.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in _DRIVE_RETRYABLE_STATUSES and attempt < _DRIVE_MAX_RETRIES:
                retry_after = _parse_retry_after_header(exc.headers)
                delay = (
                    retry_after
                    if retry_after is not None
                    else min(_DRIVE_RETRY_MAX_SEC, _DRIVE_RETRY_BASE_SEC * (2**attempt))
                )
                try:
                    exc.close()
                except Exception:
                    pass
                sleep_fn(delay)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < _DRIVE_MAX_RETRIES:
                delay = min(_DRIVE_RETRY_MAX_SEC, _DRIVE_RETRY_BASE_SEC * (2**attempt))
                sleep_fn(delay)
                continue
            raise
    raise RuntimeError("Drive API request retries exhausted")


def _drive_download_to_path(
    access_token: str,
    file_id: str,
    dest_path: Path,
    *,
    max_bytes: int = MAX_AUDIO_DOWNLOAD_BYTES,
) -> Path:
    """Download a staged Drive audio file directly from Colab with bounded size."""
    clean_id = file_id.strip()
    if not clean_id or clean_id.lower() == "root" or not _DRIVE_ID_RE.fullmatch(clean_id):
        raise ValueError("Invalid Drive file ID")
    url = f"https://www.googleapis.com/drive/v3/files/{clean_id}?alt=media&supportsAllDrives=true"
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
    for attempt in range(_DRIVE_MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
        written = 0
        try:
            with _drive_urlopen(req, timeout=180.0) as resp, tmp_path.open("wb") as handle:
                while chunk := resp.read(1024 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        raise ValueError("Drive download exceeded maximum byte limit")
                    handle.write(chunk)
            if written <= 0:
                raise ValueError("Drive download returned empty file")
            tmp_path.replace(dest_path)
            break
        except (urllib.error.URLError, TimeoutError, OSError):
            tmp_path.unlink(missing_ok=True)
            if attempt < _DRIVE_MAX_RETRIES:
                time.sleep(min(_DRIVE_RETRY_MAX_SEC, _DRIVE_RETRY_BASE_SEC * (2**attempt)))
                continue
            raise
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    log(f"Direct Drive audio download complete -> {dest_path} ({dest_path.stat().st_size} B)")
    return dest_path


def _consume_remote_secrets_file() -> str:
    """Read and immediately unlink single-use `HAKIMI_SECRETS_FILE` from disk."""
    sec_path_raw = os.environ.pop("HAKIMI_SECRETS_FILE", "").strip()
    if not sec_path_raw:
        return ""
    sec_path = Path(sec_path_raw)
    token = ""
    try:
        raw = sec_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            token = str(data.get("HAKIMI_DRIVE_ACCESS_TOKEN") or "").strip()
            for k, v in data.items():
                if k == "HAKIMI_DRIVE_ACCESS_TOKEN":
                    continue
                if isinstance(k, str) and k and v is not None:
                    val = str(v)
                    if len(val) >= 6:
                        _ACTIVE_SECRETS.add(val)
                    os.environ[k] = val
    except Exception:
        pass
    finally:
        try:
            sec_path.unlink(missing_ok=True)
        except OSError:
            pass
    return token


def _run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        cmd,
        shell=False,
        stdin=subprocess.DEVNULL,
        env=merged_env,
        text=True,
        capture_output=capture,
        check=check,
    )


def _find_uv() -> str:
    for candidate in (
        shutil.which("uv"),
        str(Path.home() / ".local" / "bin" / "uv"),
        "/usr/local/bin/uv",
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return ""


def _ensure_uv() -> str:
    uv = _find_uv()
    if uv:
        return uv
    _run([sys.executable, "-m", "pip", "install", "-q", "uv"], check=True)
    uv = _find_uv()
    if not uv:
        raise RuntimeError("uv binary not found after installation")
    return uv


def _ensure_ffmpeg() -> None:
    if shutil.which("ffmpeg"):
        return
    _run(["apt-get", "update", "-qq"], check=False)
    _run(["apt-get", "install", "-y", "-qq", "ffmpeg"], check=True)


def _collect_cuda12_lib_dirs(*venvs: Path) -> list[str]:
    """Collect CUDA 12 / cuDNN shared-library dirs across venvs for ctranslate2/faster-whisper."""
    found: list[str] = []
    seen: set[str] = set()
    search_roots: list[Path] = []
    for venv in venvs:
        lib_root = venv / "lib"
        if lib_root.is_dir():
            search_roots.extend(sorted(lib_root.glob("python*/site-packages/nvidia/*/lib")))
    for sys_root in (Path("/usr/local/lib"), Path("/usr/lib")):
        if sys_root.is_dir():
            search_roots.extend(sorted(sys_root.glob("python*/dist-packages/nvidia/*/lib")))
            search_roots.extend(sorted(sys_root.glob("python*/site-packages/nvidia/*/lib")))
    for nvidia_dir in search_roots:
        if not nvidia_dir.is_dir():
            continue
        has_cuda12_lib = any(
            any(nvidia_dir.glob(pattern))
            for pattern in ("libcublas*.so.12*", "libcudnn*.so.9*", "libcudart*.so.12*")
        )
        if not has_cuda12_lib:
            continue
        resolved = str(nvidia_dir.resolve())
        if resolved not in seen:
            seen.add(resolved)
            found.append(resolved)
    return found


def _validate_model_size(model_size: str) -> str:
    cleaned = str(model_size or DEFAULT_MODEL_SIZE).strip().lower()
    if cleaned not in VALID_MODEL_SIZES:
        raise ValueError(f"Unsupported whisper model_size: {model_size!r}")
    return cleaned


def _validate_language(language: str) -> str:
    cleaned = str(language or DEFAULT_LANGUAGE).strip().lower()
    if cleaned not in VALID_LANGUAGES:
        raise ValueError(f"Unsupported whisper language: {language!r}")
    return cleaned


def build_bounded_transcript_payload(
    raw_segments: list[dict[str, Any]],
    *,
    language: str,
    language_probability: float,
    duration_sec: float,
    model_size: str,
    device: str,
    compute_type: str = "",
    max_segments: int = MAX_TRANSCRIPT_SEGMENTS,
    max_chars: int = MAX_TRANSCRIPT_CHARS,
) -> dict[str, Any]:
    """Normalize and strictly bound Whisper segments to protect memory and transport."""
    bounded_segments: list[dict[str, Any]] = []
    total_chars = 0
    truncated = False

    for raw in raw_segments:
        if not isinstance(raw, dict):
            continue
        text = " ".join(str(raw.get("text") or "").split()).strip()
        if not text:
            continue
        if len(bounded_segments) >= max_segments:
            truncated = True
            break
        remaining = max_chars - total_chars
        if remaining <= 0:
            truncated = True
            break
        if len(text) > remaining:
            text = text[:remaining].rstrip()
            truncated = True
            if not text:
                break
        try:
            start_f = float(raw.get("start", 0.0))
            end_f = float(raw.get("end", start_f))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start_f) and math.isfinite(end_f)):
            continue
        start_f = max(0.0, round(start_f, 2))
        end_f = max(start_f, round(end_f, 2))
        bounded_segments.append({"start": start_f, "end": end_f, "text": text})
        total_chars += len(text)
        if truncated:
            break

    clean_prob = (
        round(max(0.0, min(1.0, float(language_probability))), 4)
        if isinstance(language_probability, (int, float))
        and not isinstance(language_probability, bool)
        and math.isfinite(float(language_probability))
        else 0.0
    )
    clean_dur = (
        round(max(0.0, float(duration_sec)), 2)
        if isinstance(duration_sec, (int, float))
        and not isinstance(duration_sec, bool)
        and math.isfinite(float(duration_sec))
        else 0.0
    )
    return {
        "language": str(language or "unknown").strip()[:16] or "unknown",
        "language_probability": clean_prob,
        "duration_sec": clean_dur,
        "model_size": str(model_size or DEFAULT_MODEL_SIZE).strip(),
        "device": str(device or "unknown").strip()[:16],
        "compute_type": str(compute_type or "").strip()[:24],
        "segment_count": len(bounded_segments),
        "truncated": truncated,
        "segments": bounded_segments,
    }


def action_setup(
    *,
    force: bool = False,
    venv_dir: Path = DEFAULT_WHISPER_VENV,
    marker_path: Path = WHISPER_SETUP_MARKER,
) -> None:
    """Idempotently install/reuse `/content/whisper-venv` with faster-whisper + CUDA12 libs."""
    whisper_py = venv_dir / "bin" / "python"
    if not force and marker_path.is_file() and whisper_py.exists():
        log(f"Reusing warm whisper venv at {venv_dir}.")
        return
    _ensure_ffmpeg()
    uv_bin = _ensure_uv()
    if force and venv_dir.exists():
        shutil.rmtree(venv_dir, ignore_errors=True)
    if not whisper_py.exists():
        _run([uv_bin, "venv", "--python", "3.11", str(venv_dir)], check=True)
    _run(
        [
            uv_bin,
            "pip",
            "install",
            "--python",
            str(whisper_py),
            *WHISPER_PIP_PACKAGES,
        ],
        check=True,
    )
    cuda12_dirs = _collect_cuda12_lib_dirs(
        venv_dir, DEFAULT_SEP_VENV, DEFAULT_SVC_VENV, DEFAULT_RVC_VENV
    )
    extra_env = None
    if cuda12_dirs:
        prev_ld = os.environ.get("LD_LIBRARY_PATH", "").strip()
        extra_env = {"LD_LIBRARY_PATH": ":".join(cuda12_dirs + ([prev_ld] if prev_ld else []))}
    _run(
        [str(whisper_py), "-c", "import faster_whisper, numpy; print('whisper_ok')"],
        env=extra_env,
        check=True,
    )
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text("ok\n", encoding="utf-8")
    log(f"Whisper setup completed -> {venv_dir}")


_TRANSCRIBE_INNER_SCRIPT = """import json, subprocess, sys
import numpy as np
from faster_whisper import WhisperModel

audio_path = sys.argv[1]
model_size = sys.argv[2]
lang_arg = sys.argv[3]
language = None if (not lang_arg or lang_arg == "auto") else lang_arg

def _load_audio_16k(path):
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-protocol_whitelist",
            "file",
            "-i",
            path,
            "-vn",
            "-sn",
            "-dn",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "f32le",
            "-",
        ],
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        err_tail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-300:]
        raise RuntimeError(f"ffmpeg 16k decode failed (rc={proc.returncode}): {err_tail}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()

audio = _load_audio_16k(audio_path)
duration_sec = round(float(audio.size) / 16000.0, 2)
if audio.size == 0:
    print(
        "__WHISPER_PAYLOAD__="
        + json.dumps(
            {
                "language": language or "unknown",
                "language_probability": 0.0,
                "duration_sec": 0.0,
                "device": "none",
                "compute_type": "",
                "segments": [],
            },
            ensure_ascii=False,
        )
    )
    sys.exit(0)

def _run_attempt(device, compute_type):
    model = WhisperModel(model_size, device=device, compute_type=compute_type)
    try:
        segs, info = model.transcribe(audio, language=language, vad_filter=True)
        return list(segs), info
    except Exception as vad_exc:
        print(
            f"[whisper] vad_filter=True failed on {device}/{compute_type} "
            f"({type(vad_exc).__name__}: {vad_exc}); retrying without VAD.",
            file=sys.stderr,
        )
        segs, info = model.transcribe(audio, language=language, vad_filter=False)
        return list(segs), info

seg_list = None
info = None
used_device = "cuda"
used_compute = "float16"
last_exc = None
for dev, ctype in (("cuda", "float16"), ("cuda", "int8_float16"), ("cpu", "int8")):
    try:
        used_device = dev
        used_compute = ctype
        seg_list, info = _run_attempt(dev, ctype)
        break
    except Exception as exc:
        last_exc = exc
        print(
            f"[whisper] {dev}/{ctype} failed ({type(exc).__name__}: {exc}); trying fallback.",
            file=sys.stderr,
        )

if seg_list is None:
    raise RuntimeError(f"All whisper backends failed: {last_exc}")

out_segs = [{"start": float(s.start), "end": float(s.end), "text": s.text} for s in seg_list]
detected_lang = getattr(info, "language", None) or language or "unknown"
lang_prob = float(getattr(info, "language_probability", 0.0) or 0.0)
info_dur = float(getattr(info, "duration", 0.0) or 0.0)
eff_dur = info_dur if info_dur > 0.0 else duration_sec
print(
    f"[whisper] transcribed {len(out_segs)} segment(s) on {used_device}/{used_compute} "
    f"(lang={detected_lang}, prob={lang_prob:.2f}, dur={eff_dur:.1f}s).",
    file=sys.stderr,
)
print(
    "__WHISPER_PAYLOAD__="
    + json.dumps(
        {
            "language": detected_lang,
            "language_probability": lang_prob,
            "duration_sec": eff_dur,
            "device": used_device,
            "compute_type": used_compute,
            "segments": out_segs,
        },
        ensure_ascii=False,
    )
)
"""


def _run_whisper_subprocess(
    whisper_py: str,
    audio_path: Path,
    *,
    model_size: str,
    language: str,
) -> dict[str, Any]:
    candidate_venvs: list[Path] = []
    try:
        py_path = Path(whisper_py)
        if py_path.is_absolute() or len(py_path.parts) > 1:
            candidate_venvs.append(py_path.resolve().parent.parent)
    except Exception:
        pass
    for default_venv in (
        DEFAULT_WHISPER_VENV,
        DEFAULT_SEP_VENV,
        DEFAULT_SVC_VENV,
        DEFAULT_RVC_VENV,
    ):
        if default_venv not in candidate_venvs:
            candidate_venvs.append(default_venv)
    cuda12_dirs = _collect_cuda12_lib_dirs(*candidate_venvs)
    extra_env: dict[str, str] | None = None
    if cuda12_dirs:
        prev_ld = os.environ.get("LD_LIBRARY_PATH", "").strip()
        extra_env = {"LD_LIBRARY_PATH": ":".join(cuda12_dirs + ([prev_ld] if prev_ld else []))}

    proc = _run(
        [whisper_py, "-c", _TRANSCRIBE_INNER_SCRIPT, str(audio_path), model_size, language],
        env=extra_env,
        check=False,
        capture=True,
    )
    if proc.stderr:
        for line in proc.stderr.strip().splitlines():
            log(f"stderr: {line}")
    if proc.returncode != 0:
        tail = scrub_secrets((proc.stderr or proc.stdout or "").strip()[-400:])
        raise RuntimeError(f"faster-whisper failed (rc={proc.returncode}): {tail}")
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("__WHISPER_PAYLOAD__="):
            raw = line.split("=", 1)[1].strip()
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
    raise RuntimeError("faster-whisper did not emit __WHISPER_PAYLOAD__ marker")


def action_transcribe(
    *,
    audio_path: Path,
    output_json: Path = DEFAULT_OUTPUT_JSON,
    model_size: str = DEFAULT_MODEL_SIZE,
    language: str = DEFAULT_LANGUAGE,
    expected_sha256: str = "",
    drive_token: str = "",
    drive_file_id: str = "",
    venv_dir: Path = DEFAULT_WHISPER_VENV,
    marker_path: Path = WHISPER_SETUP_MARKER,
    cleanup_audio: bool = True,
) -> dict[str, Any]:
    """Download/verify staged audio, run faster-whisper, and write bounded JSON result."""
    clean_model = _validate_model_size(model_size)
    clean_lang = _validate_language(language)
    clean_sha = expected_sha256.strip().lower()
    if clean_sha and not _SHA256_RE.fullmatch(clean_sha):
        raise ValueError("Invalid expected SHA-256")

    downloaded_from_drive = False
    if drive_token and drive_file_id:
        try:
            _drive_download_to_path(drive_token, drive_file_id, audio_path)
            downloaded_from_drive = True
        except Exception as exc:
            err_msg = scrub_secrets(f"{type(exc).__name__}: {exc}")
            print(f"{DRIVE_DIRECT_ERROR_PREFIX}{err_msg}", flush=True)
            raise RuntimeError(f"drive_direct_download_failed: {err_msg}") from None

    if not audio_path.is_file():
        raise FileNotFoundError(f"Whisper audio input missing: {audio_path}")

    try:
        if clean_sha:
            actual_sha = sha256_file(audio_path)
            if actual_sha.lower() != clean_sha:
                raise ValueError("whisper_audio_sha256_mismatch")

        action_setup(force=False, venv_dir=venv_dir, marker_path=marker_path)
        whisper_py = str(venv_dir / "bin" / "python")
        raw_res = _run_whisper_subprocess(
            whisper_py,
            audio_path,
            model_size=clean_model,
            language=clean_lang,
        )
        bounded = build_bounded_transcript_payload(
            raw_res.get("segments") if isinstance(raw_res.get("segments"), list) else [],
            language=str(raw_res.get("language") or clean_lang),
            language_probability=float(raw_res.get("language_probability") or 0.0),
            duration_sec=float(raw_res.get("duration_sec") or 0.0),
            model_size=clean_model,
            device=str(raw_res.get("device") or "unknown"),
            compute_type=str(raw_res.get("compute_type") or ""),
        )
        output_json.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = output_json.with_suffix(output_json.suffix + ".tmp")
        tmp_out.write_text(json.dumps(bounded, ensure_ascii=False), encoding="utf-8")
        tmp_out.replace(output_json)

        summary = {
            "language": bounded["language"],
            "language_probability": bounded["language_probability"],
            "duration_sec": bounded["duration_sec"],
            "model_size": bounded["model_size"],
            "device": bounded["device"],
            "segment_count": bounded["segment_count"],
            "truncated": bounded["truncated"],
            "drive_direct_input": downloaded_from_drive,
            "output_json": str(output_json),
        }
        print(WHISPER_RESULT_PREFIX + json.dumps(summary, ensure_ascii=False), flush=True)
        return bounded
    finally:
        if cleanup_audio:
            try:
                audio_path.unlink(missing_ok=True)
            except OSError:
                pass


def _handle_env_setup(_drive_token: str) -> None:
    force = os.environ.get("HAKIMI_WHISPER_FORCE_SETUP", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    action_setup(force=force)


def _handle_env_transcribe(drive_token: str) -> None:
    audio_path = Path(
        os.environ.get("HAKIMI_WHISPER_AUDIO_PATH", str(DEFAULT_WORK_DIR / "input_audio.mp3"))
    )
    output_json = Path(os.environ.get("HAKIMI_WHISPER_OUTPUT_JSON", str(DEFAULT_OUTPUT_JSON)))
    model_size = os.environ.get("HAKIMI_WHISPER_MODEL_SIZE", DEFAULT_MODEL_SIZE)
    language = os.environ.get("HAKIMI_WHISPER_LANGUAGE", DEFAULT_LANGUAGE)
    expected_sha256 = os.environ.get("HAKIMI_WHISPER_AUDIO_SHA256", "")
    drive_file_id = os.environ.get("HAKIMI_WHISPER_AUDIO_FILE_ID", "").strip()
    action_transcribe(
        audio_path=audio_path,
        output_json=output_json,
        model_size=model_size,
        language=language,
        expected_sha256=expected_sha256,
        drive_token=drive_token,
        drive_file_id=drive_file_id,
    )


_ENV_ACTION_HANDLERS = {
    "setup": _handle_env_setup,
    "transcribe": _handle_env_transcribe,
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Colab GPU Whisper transcription worker.")
    sub = parser.add_subparsers(dest="action", required=True)

    p_setup = sub.add_parser("setup")
    p_setup.add_argument("--force", action="store_true")

    p_tx = sub.add_parser("transcribe")
    p_tx.add_argument("--audio", type=Path, required=True)
    p_tx.add_argument("--output-json", type=Path, default=DEFAULT_OUTPUT_JSON)
    p_tx.add_argument("--model-size", choices=VALID_MODEL_SIZES, default=DEFAULT_MODEL_SIZE)
    p_tx.add_argument("--language", choices=VALID_LANGUAGES, default=DEFAULT_LANGUAGE)
    p_tx.add_argument("--expected-sha256", default="")
    p_tx.add_argument("--keep-audio", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    actions = set(_ENV_ACTION_HANDLERS)
    env_action = os.environ.get("HAKIMI_COLAB_ACTION", "").strip()
    effective_argv = sys.argv[1:] if argv is None else argv
    file_token = _consume_remote_secrets_file()
    env_token = os.environ.pop("HAKIMI_DRIVE_ACCESS_TOKEN", "").strip()
    drive_token = file_token or env_token
    if drive_token:
        _ACTIVE_SECRETS.add(drive_token)

    try:
        if env_action and (
            argv is None and (not effective_argv or effective_argv[0] not in actions)
        ):
            handler = _ENV_ACTION_HANDLERS.get(env_action)
            if handler is None:
                raise ValueError(f"Unsupported HAKIMI_COLAB_ACTION: {env_action!r}")
            handler(drive_token)
        else:
            args = _build_parser().parse_args(effective_argv)
            if args.action == "setup":
                action_setup(force=args.force)
            elif args.action == "transcribe":
                action_transcribe(
                    audio_path=args.audio,
                    output_json=args.output_json,
                    model_size=args.model_size,
                    language=args.language,
                    expected_sha256=args.expected_sha256,
                    cleanup_audio=not args.keep_audio,
                )
        print(f"{STATUS_PREFIX}OK", flush=True)
        return 0
    except Exception as exc:
        safe_err = scrub_secrets(exc)
        print(f"{STATUS_PREFIX}ERROR:{safe_err}", flush=True)
        if safe_err != str(exc):
            raise RuntimeError(safe_err) from None
        raise
    finally:
        if drive_token:
            _ACTIVE_SECRETS.discard(drive_token)


if __name__ == "__main__":
    _rc = main()
    if _rc:
        raise SystemExit(_rc)
