"""Colab GPU Whisper long-video transcription job handler for `colab_worker`.

Strictly isolated from Bilibili credentials and cookies: operates exclusively on
transient audio files staged inside Google Drive `Hakimi_Songs/cache/` and verified
via SHA-256 and strict folder-parent scoping.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import math
import re
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import (
    VALID_SHA256_RE,
    EphemeralDriveError,
    JobHandler,
    JobValidationError,
    WorkerJobContext,
    register_job_handler,
    reject_bool_num,
    sanitize_filename,
    validate_drive_id,
)

WHISPER_JOB_TYPE = "whisper_transcribe"
WhisperLanguage = Literal["auto", "zh", "en", "ja", "ko"]
WhisperModelSize = Literal["small", "medium", "large-v3-turbo"]

MAX_TRANSCRIPT_SEGMENTS = 1200
MAX_TRANSCRIPT_CHARS = 48_000
MAX_TRANSCRIPT_JSON_BYTES = 4 * 1024 * 1024
MAX_WHISPER_AUDIO_BYTES = 100 * 1024 * 1024
WARM_ELIGIBLE_GPUS = frozenset({"L4", "T4"})
_BVID_RE = re.compile(r"^BV[1-9A-HJ-NP-Za-km-z]{10}$")
_SAFE_AUDIO_EXTS = frozenset({".mp3", ".m4a", ".wav", ".ogg", ".opus", ".flac"})


def _load_colab_rvc_module():
    if "colab_rvc" in sys.modules:
        return sys.modules["colab_rvc"]
    mod_path = Path(__file__).resolve().parents[1] / "colab_rvc.py"
    spec = importlib.util.spec_from_file_location("colab_rvc", mod_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load sibling module {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["colab_rvc"] = mod
    spec.loader.exec_module(mod)
    return mod


colab_rvc_mod = _load_colab_rvc_module()


def _filter_runner_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Pass only keyword arguments accepted by `fn` (preserving test stub compatibility)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return kwargs
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


def _runner_accepts_direct_drive(fn: Callable[..., Any]) -> bool:
    if fn is run_whisper_pipeline:
        return True
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return "drive_access_token" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


class WhisperTranscribePayload(BaseModel):
    """Strict payload schema for `whisper_transcribe` GPU jobs."""

    model_config = ConfigDict(extra="forbid")

    bvid: str = Field(pattern=r"^BV[1-9A-HJ-NP-Za-km-z]{10}$")
    page: int = Field(default=1, ge=1, le=999)
    audio_file_id: str = Field(min_length=1, max_length=128)
    audio_filename: str = Field(min_length=1, max_length=160)
    audio_sha256: str = Field(min_length=64, max_length=64)
    duration_sec: float = Field(gt=0.0, le=7200.0, allow_inf_nan=False)
    language: WhisperLanguage = "auto"
    model_size: WhisperModelSize = "large-v3-turbo"

    @field_validator("page", "duration_sec", mode="before")
    @classmethod
    def _check_numeric_not_bool(cls, v: Any, info: Any) -> Any:
        return reject_bool_num(v, name=str(info.field_name))

    @field_validator("audio_file_id")
    @classmethod
    def _check_audio_file_id(cls, v: str) -> str:
        return validate_drive_id(v, allow_empty=False)

    @field_validator("audio_filename")
    @classmethod
    def _check_audio_filename(cls, v: str) -> str:
        return sanitize_filename(v)

    @field_validator("audio_sha256", mode="before")
    @classmethod
    def _check_audio_sha256(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("audio_sha256 must be a string")
        cleaned = v.strip().lower()
        if not VALID_SHA256_RE.fullmatch(cleaned):
            raise ValueError("invalid audio_sha256")
        return cleaned


def _normalize_transcript_result(
    raw: dict[str, Any],
    *,
    fallback_duration: float,
    fallback_model: str,
    fallback_language: str,
) -> dict[str, Any]:
    raw_segments = raw.get("segments") if isinstance(raw.get("segments"), list) else []
    bounded: list[dict[str, Any]] = []
    total_chars = 0
    truncated = bool(raw.get("truncated", False))

    for item in raw_segments:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get("text") or "").split()).strip()
        if not text:
            continue
        if len(bounded) >= MAX_TRANSCRIPT_SEGMENTS:
            truncated = True
            break
        remaining = MAX_TRANSCRIPT_CHARS - total_chars
        if remaining <= 0:
            truncated = True
            break
        if len(text) > remaining:
            text = text[:remaining].rstrip()
            truncated = True
            if not text:
                break
        try:
            start_f = float(item.get("start", 0.0))
            end_f = float(item.get("end", start_f))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start_f) and math.isfinite(end_f)):
            continue
        start_f = max(0.0, round(start_f, 2))
        end_f = max(start_f, round(end_f, 2))
        bounded.append({"start": start_f, "end": end_f, "text": text})
        total_chars += len(text)
        if truncated:
            break

    raw_prob = raw.get("language_probability", 0.0)
    try:
        prob = float(raw_prob) if not isinstance(raw_prob, bool) else 0.0
    except (TypeError, ValueError):
        prob = 0.0
    if not math.isfinite(prob):
        prob = 0.0
    prob = round(max(0.0, min(1.0, prob)), 4)

    raw_dur = raw.get("duration_sec", fallback_duration)
    try:
        dur = float(raw_dur) if not isinstance(raw_dur, bool) else fallback_duration
    except (TypeError, ValueError):
        dur = fallback_duration
    if not math.isfinite(dur) or dur <= 0.0:
        dur = fallback_duration

    return {
        "language": str(raw.get("language") or fallback_language or "unknown").strip()[:16]
        or "unknown",
        "language_probability": prob,
        "duration_sec": round(float(dur), 2),
        "model_size": str(raw.get("model_size") or fallback_model).strip()[:32],
        "device": str(raw.get("device") or "unknown").strip()[:16],
        "segment_count": len(bounded),
        "truncated": truncated,
        "segments": bounded,
    }


def _safe_audio_ext(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    return ext if ext in _SAFE_AUDIO_EXTS else ".mp3"


def run_whisper_pipeline(
    *,
    session: str,
    gpu_spec: str,
    audio_path: Path | None = None,
    drive_access_token: str = "",
    drive_audio_file_id: str = "",
    audio_sha256: str = "",
    audio_ext: str = ".mp3",
    model_size: str = "large-v3-turbo",
    language: str = "auto",
    duration_sec: float = 0.0,
    out_dir: Path,
    ensure_local_audio_fn: Callable[[], Path] | None = None,
    reuse_session: bool = False,
    reused_gpu: str = "",
    reused_whisper_ready: bool = False,
    keep_session_on_success: bool = False,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> dict[str, Any]:
    """Orchestrate a Colab GPU Whisper transcription job via `scripts/colab_remote_whisper.py`."""
    _ = deadline_monotonic
    colab_rvc_mod._check_cancelled(cancel_event)
    remote_script = colab_rvc_mod.REMOTE_WHISPER_WORKER_PATH
    ext = audio_ext if audio_ext in _SAFE_AUDIO_EXTS else ".mp3"
    remote_audio_path = f"/content/whisper_work/input_audio{ext}"
    remote_json_path = "/content/whisper_out/transcript.json"

    assigned_gpu = ""
    session_kept = False
    drive_direct_used = False
    drive_direct_fallback = False

    if reuse_session and reused_gpu:
        assigned_gpu = str(reused_gpu).strip().upper()
    else:
        assigned_gpu = str(
            colab_rvc_mod.provision_gpu(
                session,
                gpu=gpu_spec,
                **colab_rvc_mod._cancel_kwargs(colab_rvc_mod.provision_gpu, cancel_event),
            )
        ).upper()

    succeeded = False
    try:
        colab_rvc_mod._check_cancelled(cancel_event)
        if not (reuse_session and reused_whisper_ready):
            colab_rvc_mod.exec_remote_worker(
                session,
                "setup",
                {},
                remote_script_path=remote_script,
                **colab_rvc_mod._cancel_kwargs(colab_rvc_mod.exec_remote_worker, cancel_event),
            )

        colab_rvc_mod._check_cancelled(cancel_event)
        base_env: dict[str, str] = {
            "HAKIMI_WHISPER_AUDIO_PATH": remote_audio_path,
            "HAKIMI_WHISPER_OUTPUT_JSON": remote_json_path,
            "HAKIMI_WHISPER_MODEL_SIZE": model_size,
            "HAKIMI_WHISPER_LANGUAGE": language,
            "HAKIMI_WHISPER_AUDIO_SHA256": audio_sha256,
        }

        tx_out = ""
        use_direct = bool(drive_access_token and drive_audio_file_id)
        if use_direct:
            direct_env = {
                **base_env,
                "HAKIMI_DRIVE_ACCESS_TOKEN": drive_access_token,
                "HAKIMI_WHISPER_AUDIO_FILE_ID": drive_audio_file_id,
            }
            try:
                tx_out = colab_rvc_mod.exec_remote_worker(
                    session,
                    "transcribe",
                    direct_env,
                    remote_script_path=remote_script,
                    **colab_rvc_mod._cancel_kwargs(colab_rvc_mod.exec_remote_worker, cancel_event),
                )
                drive_direct_used = True
            except RuntimeError as exc:
                if "drive_direct_download_failed" not in str(exc) or (
                    audio_path is None and ensure_local_audio_fn is None
                ):
                    raise
                drive_direct_fallback = True
                use_direct = False

        if not use_direct:
            local_audio = audio_path
            if local_audio is None:
                if ensure_local_audio_fn is None:
                    raise EphemeralDriveError(
                        "whisper_audio_not_found",
                        "No local Whisper audio fallback available",
                    )
                local_audio = ensure_local_audio_fn()
            colab_rvc_mod.upload_file_chunked(
                session,
                local_audio,
                remote_audio_path,
                tag=f"whisper_{session}",
                **colab_rvc_mod._cancel_kwargs(colab_rvc_mod.upload_file_chunked, cancel_event),
            )
            tx_out = colab_rvc_mod.exec_remote_worker(
                session,
                "transcribe",
                base_env,
                remote_script_path=remote_script,
                **colab_rvc_mod._cancel_kwargs(colab_rvc_mod.exec_remote_worker, cancel_event),
            )

        colab_rvc_mod._check_cancelled(cancel_event)
        out_dir.mkdir(parents=True, exist_ok=True)
        local_json = out_dir / "transcript.json"
        colab_rvc_mod._run_colab(
            ["download", "-s", session, remote_json_path, str(local_json)],
            check=True,
            stream=False,
            idle_timeout=90.0,
            **colab_rvc_mod._cancel_kwargs(colab_rvc_mod._run_colab, cancel_event),
        )
        if not local_json.is_file():
            raise RuntimeError("Whisper transcript JSON missing after download")
        if local_json.stat().st_size > MAX_TRANSCRIPT_JSON_BYTES:
            raise RuntimeError("Whisper transcript JSON exceeded size limit")
        raw_transcript = json.loads(local_json.read_text(encoding="utf-8"))
        if not isinstance(raw_transcript, dict):
            raise RuntimeError("Whisper transcript JSON is not an object")

        parsed_summary = colab_rvc_mod._parse_prefixed_json(tx_out, "__HAKIMI_WHISPER_RESULT__=")
        if isinstance(parsed_summary, dict) and parsed_summary.get("drive_direct_input"):
            drive_direct_used = True

        normalized = _normalize_transcript_result(
            raw_transcript,
            fallback_duration=duration_sec,
            fallback_model=model_size,
            fallback_language=language,
        )
        succeeded = True
        can_keep = (
            keep_session_on_success
            and assigned_gpu in WARM_ELIGIBLE_GPUS
            and not (cancel_event is not None and cancel_event.is_set())
        )
        session_kept = bool(can_keep)
        return {
            "assigned_gpu": assigned_gpu,
            "session_kept": session_kept,
            "transcript": normalized,
            "acceleration": {
                "drive_direct": drive_direct_used,
                "drive_direct_fallback": drive_direct_fallback,
                "warm_reused": bool(reuse_session),
            },
        }
    finally:
        if not (succeeded and session_kept):
            try:
                colab_rvc_mod.stop_session(session)
            except Exception:
                pass


class WhisperTranscribeHandler(JobHandler):
    """Colab GPU handler for long-video Whisper transcription."""

    job_type = WHISPER_JOB_TYPE
    payload_model = WhisperTranscribePayload
    allow_warm_keepalive = True
    allowed_error_codes = frozenset(
        {
            "whisper_audio_not_found",
            "whisper_audio_sha256_mismatch",
            "whisper_transcribe_failed",
        }
    )

    def validate_payload(self, payload: dict[str, Any]) -> WhisperTranscribePayload:
        if not isinstance(payload, dict):
            raise JobValidationError("colab_invalid_job", "payload must be an object")
        return WhisperTranscribePayload.model_validate(payload)

    def run_sync(
        self,
        ctx: WorkerJobContext,
        parsed_payload: WhisperTranscribePayload,
    ) -> tuple[dict[str, Any], str]:
        payload = parsed_payload
        drive_ctx, drive = ctx.build_ephemeral_drive(required_roles=("cache",))

        ctx_audio_id = drive_ctx.files.whisper_audio_file_id
        if ctx_audio_id and ctx_audio_id != payload.audio_file_id:
            raise EphemeralDriveError(
                "drive_file_outside_scope",
                "Payload audio_file_id does not match authorized dispatch_context",
            )
        ctx_sha = drive_ctx.files.whisper_audio_sha256
        if ctx_sha and ctx_sha != payload.audio_sha256:
            raise EphemeralDriveError(
                "whisper_audio_sha256_mismatch",
                "Payload audio_sha256 does not match authorized dispatch_context",
            )
        resolved_audio_id = ctx_audio_id or payload.audio_file_id
        audio_meta = drive.verify_file_in_folders(resolved_audio_id, allowed_roles=("cache",))
        resolved_name = (
            drive_ctx.files.whisper_audio_name
            or payload.audio_filename
            or str(audio_meta.get("name") or "whisper_audio.mp3")
        )
        audio_ext = _safe_audio_ext(resolved_name)

        whisper_runner = ctx.overrides.get("whisper_runner") or run_whisper_pipeline
        warm_claim = ctx.claim_warm_session()

        use_direct_drive = bool(
            ctx.config.drive_direct_enabled and _runner_accepts_direct_drive(whisper_runner)
        )
        drive_token = drive_ctx.access_token if use_direct_drive else ""
        token_fallback = bool(use_direct_drive and not drive_token)

        with tempfile.TemporaryDirectory(prefix=f"hakimi_whisper_{ctx.job_id[:8]}_") as tmp:
            tmp_dir = Path(tmp)
            source_dir = tmp_dir / "source"
            out_dir = tmp_dir / "out"
            source_dir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)

            def _download_local_audio() -> Path:
                local_dst = drive.download_file(
                    resolved_audio_id,
                    source_dir / f"audio{audio_ext}",
                    allowed_roles=("cache",),
                    max_bytes=MAX_WHISPER_AUDIO_BYTES,
                )
                actual_sha = _sha256_file(local_dst)
                if actual_sha.lower() != payload.audio_sha256:
                    raise EphemeralDriveError(
                        "whisper_audio_sha256_mismatch",
                        "Downloaded Whisper audio SHA-256 mismatch",
                    )
                return local_dst

            local_audio_path: Path | None = None if drive_token else _download_local_audio()
            if ctx.is_cancelled():
                raise RuntimeError("cancelled")

            want_keep_warm = (
                ctx.can_keep_warm(warm_claim.gpu)
                if warm_claim.reused
                else any(ctx.can_keep_warm(g) for g in ctx.gpu_candidates)
            )
            runner_kwargs: dict[str, Any] = {
                "session": ctx.session_name,
                "gpu_spec": ",".join(ctx.gpu_candidates),
                "audio_path": local_audio_path,
                "drive_access_token": drive_token,
                "drive_audio_file_id": resolved_audio_id if drive_token else "",
                "audio_sha256": payload.audio_sha256,
                "audio_ext": audio_ext,
                "model_size": payload.model_size,
                "language": payload.language,
                "duration_sec": payload.duration_sec,
                "out_dir": out_dir,
                "ensure_local_audio_fn": _download_local_audio,
                "reuse_session": warm_claim.reused,
                "reused_gpu": warm_claim.gpu,
                "reused_whisper_ready": bool(getattr(warm_claim, "whisper_ready", False)),
                "keep_session_on_success": want_keep_warm,
                "cancel_event": ctx.cancel_event,
                "deadline_monotonic": ctx.deadline_monotonic(),
            }
            if ctx.is_cancelled():
                raise RuntimeError("cancelled")
            pipe_res = whisper_runner(**_filter_runner_kwargs(whisper_runner, runner_kwargs))

            assigned_gpu = str(
                pipe_res.get("assigned_gpu") or warm_claim.gpu or ctx.gpu_candidates[0]
            )
            if pipe_res.get("session_kept"):
                ctx.park_or_stop_warm_session(assigned_gpu, prior_warm=warm_claim.entry)

            raw_tx = (
                pipe_res.get("transcript") if isinstance(pipe_res.get("transcript"), dict) else {}
            )
            if not raw_tx and isinstance(pipe_res.get("segments"), list):
                raw_tx = pipe_res
            normalized = _normalize_transcript_result(
                raw_tx,
                fallback_duration=payload.duration_sec,
                fallback_model=payload.model_size,
                fallback_language=payload.language,
            )
            raw_accel = pipe_res.get("acceleration")
            accel = dict(raw_accel) if isinstance(raw_accel, dict) else {}
            accel.setdefault("drive_direct", bool(drive_token))
            accel["drive_direct_fallback"] = bool(
                accel.get("drive_direct_fallback") or token_fallback
            )
            accel.setdefault("warm_reused", warm_claim.reused)

            result = {
                "bvid": payload.bvid,
                "page": payload.page,
                **normalized,
                "acceleration": accel,
            }
            return result, assigned_gpu


register_job_handler(WhisperTranscribeHandler(), replace=True)

__all__ = [
    "MAX_TRANSCRIPT_CHARS",
    "MAX_TRANSCRIPT_SEGMENTS",
    "WHISPER_JOB_TYPE",
    "WhisperLanguage",
    "WhisperModelSize",
    "WhisperTranscribeHandler",
    "WhisperTranscribePayload",
    "run_whisper_pipeline",
]
