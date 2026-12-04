"""RVC voice-conversion cover and training GPU job handlers for `colab_worker`."""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import math
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import (
    EphemeralDriveError,
    JobHandler,
    JobValidationError,
    WorkerJobContext,
    register_job_handler,
    reject_bool_num,
    sanitize_filename,
    validate_drive_id,
)

DEFAULT_BACKING_GAIN_DB = -14.0
MIN_BACKING_GAIN_DB = -24.0
MAX_BACKING_GAIN_DB = -6.0
DEFAULT_VOLUME_ENVELOPE = 0.25
DEFAULT_SKIP_DEREVERB = False
CoverEngine = Literal["dual", "yingmusic_svc", "seed_vc", "rvc"]
CANDIDATE_PRIORITY: tuple[str, ...] = ("yingmusic_svc", "seed_vc", "rvc")
RVC_DEFAULT_PARAMS: dict[str, Any] = {
    "volume_envelope": DEFAULT_VOLUME_ENVELOPE,
    "skip_dereverb": DEFAULT_SKIP_DEREVERB,
    "index_rate": 0.15,
    "protect": 0.42,
    "backing_gain_db": DEFAULT_BACKING_GAIN_DB,
    "skip_backing": True,
    "f0_method": "rmvpe",
}
_SUPPORTED_REF_AUDIO_EXTS = frozenset({".wav", ".flac", ".mp3", ".m4a", ".ogg", ".opus"})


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
    if fn is colab_rvc_mod.run_cover_pipeline or fn is colab_rvc_mod.run_train_pipeline:
        return True
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return "drive_access_token" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _probe_audio_duration_ms(path: Path, fallback_sec: float = 50.0) -> int:
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        if proc.returncode == 0:
            val = float((proc.stdout or "").strip())
            if 0.5 <= val <= 120.0:
                return int(round(val * 1000.0))
    except Exception:
        pass
    return int(round(max(1.0, min(60.0, fallback_sec)) * 1000.0))


def _find_local_ref_voice(
    model_dir: Path,
    ref_voice: str,
    model_name: str,
) -> Path | None:
    """Resolve a local zero-shot reference voice clip on host as a dev/test fallback."""
    search_dirs = [model_dir, model_dir / "ref_voices", model_dir / model_name]
    cleaned = ref_voice.strip()
    if cleaned:
        for base in search_dirs:
            if not base.is_dir():
                continue
            exact = base / cleaned
            if exact.is_file() and exact.suffix.lower() in _SUPPORTED_REF_AUDIO_EXTS:
                return exact
            for ext in sorted(_SUPPORTED_REF_AUDIO_EXTS):
                stem_match = base / f"{cleaned}{ext}"
                if stem_match.is_file():
                    return stem_match
        return None

    def _priority(name: str) -> int:
        low = name.strip().lower()
        if low == "hakimi_sing.wav":
            return 0
        if low.startswith("hakimi_sing") and low.endswith(".wav"):
            return 1
        if low.startswith("hakimi_sing"):
            return 2
        if low == "hakimi_ref.wav":
            return 3
        if low.startswith("hakimi_ref") and low.endswith(".wav"):
            return 4
        if low.startswith("hakimi_ref"):
            return 5
        return 6

    candidates: list[tuple[int, int, float, str, Path]] = []
    for dir_idx, base in enumerate(search_dirs):
        if not base.is_dir():
            continue
        for p in base.iterdir():
            if not p.is_file() or p.suffix.lower() not in _SUPPORTED_REF_AUDIO_EXTS:
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                mtime = 0.0
            candidates.append((_priority(p.name), dir_idx, -mtime, p.name.lower(), p))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[:4])
    return candidates[0][4]


def _normalize_candidate_entry(raw: dict[str, Any]) -> dict[str, Any]:
    eng = str(raw.get("engine") or raw.get("key") or "rvc").strip().lower()
    key = str(raw.get("key") or eng).strip().lower()
    status = "succeeded" if str(raw.get("status") or "").lower() == "succeeded" else "failed"
    metrics = raw.get("acoustic_metrics")
    return {
        "key": key,
        "engine": eng,
        "status": status,
        "error_code": str(raw["error_code"]) if raw.get("error_code") else None,
        "error": str(raw["error"]) if raw.get("error") else None,
        "digest": str(raw.get("digest") or ""),
        "byte_size": int(raw.get("byte_size") or 0),
        "full_byte_size": int(raw.get("full_byte_size") or 0),
        "duration_ms": int(raw.get("duration_ms") or 0),
        "drive_chorus_id": str(raw.get("drive_chorus_id") or ""),
        "drive_full_id": str(raw.get("drive_full_id") or ""),
        "chorus_filename": str(raw.get("chorus_filename") or ""),
        "full_filename": str(raw.get("full_filename") or ""),
        "loudness_gain_db": float(raw.get("loudness_gain_db") or 0.0),
        "elapsed_sec": float(raw.get("elapsed_sec") or 0.0),
        "acoustic_metrics": dict(metrics) if isinstance(metrics, dict) else {},
    }


class RvcCoverPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=80)
    artist: str = Field(default="", max_length=60)
    tags: str = Field(default="", max_length=120)
    engine: CoverEngine = "dual"
    ref_voice: str = Field(default="", max_length=160)
    ref_audio_file_id: str = Field(default="", max_length=128)
    svc_steps: int | None = Field(default=None, ge=10, le=100)
    pitch: int = Field(default=0, ge=-24, le=24)
    auto_search: bool = False
    query: str = Field(default="", max_length=120)
    inbox_file_id: str = Field(default="", max_length=128)
    inbox_filename: str = Field(default="", max_length=160)
    chorus_anchor: str = Field(default="", max_length=120)
    start_sec: str | float | int = "auto"
    duration_sec: float = Field(default=50.0, ge=5.0, le=56.0, allow_inf_nan=False)
    fallback_start_sec: float = Field(default=60.0, ge=0.0, le=600.0, allow_inf_nan=False)
    model_name: str = Field(default="hakimi", pattern=r"^[a-z0-9_-]{1,32}$")
    index_rate: float = Field(default=0.15, ge=0.0, le=1.0, allow_inf_nan=False)
    protect: float = Field(default=0.42, ge=0.0, le=0.5, allow_inf_nan=False)
    volume_envelope: float = Field(
        default=DEFAULT_VOLUME_ENVELOPE, ge=0.0, le=1.0, allow_inf_nan=False
    )
    backing_gain_db: float = Field(
        default=DEFAULT_BACKING_GAIN_DB,
        ge=MIN_BACKING_GAIN_DB,
        le=MAX_BACKING_GAIN_DB,
        allow_inf_nan=False,
    )
    skip_backing: bool = True
    skip_dereverb: bool = DEFAULT_SKIP_DEREVERB

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        cleaned = " ".join(v.split()).strip()
        if not cleaned:
            raise ValueError("title cannot be blank")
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
    def _check_numeric_not_bool(cls, v: Any, info: Any) -> Any:
        if v is None and str(info.field_name) == "svc_steps":
            return None
        return reject_bool_num(v, name=str(info.field_name))

    @field_validator("skip_backing", "skip_dereverb", mode="before")
    @classmethod
    def _check_bool_flags(cls, v: Any, info: Any) -> bool:
        if not isinstance(v, bool):
            raise ValueError(f"{info.field_name} must be a boolean")
        return v

    @field_validator("inbox_file_id", "ref_audio_file_id")
    @classmethod
    def _check_drive_file_ids(cls, v: str) -> str:
        return validate_drive_id(v, allow_empty=True)

    @field_validator("inbox_filename", "ref_voice")
    @classmethod
    def _check_safe_filenames(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            return ""
        return sanitize_filename(cleaned)

    @field_validator("start_sec")
    @classmethod
    def _check_start_sec(cls, v: str | float | int) -> str:
        if isinstance(v, bool):
            raise ValueError("invalid start_sec")
        if isinstance(v, (int, float)):
            val = float(v)
            if not math.isfinite(val) or not (0.0 <= val <= 600.0):
                raise ValueError("start_sec out of range")
            return f"{val:.2f}"
        raw = str(v).strip()
        if not raw or raw.lower() == "auto":
            return "auto"
        val = float(raw)
        if not math.isfinite(val) or not (0.0 <= val <= 600.0):
            raise ValueError("start_sec out of range")
        return f"{val:.2f}"


class RvcTrainPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_name: str = Field(default="hakimi", pattern=r"^[a-z0-9_-]{1,32}$")
    epochs: int = Field(default=150, ge=10, le=1000)
    save_every: int = Field(default=30, ge=5, le=500)
    batch_size: int = Field(default=12, ge=1, le=32)
    sample_rate: Literal[32000, 40000, 48000] = 48000
    force_dataset: bool = False

    @field_validator("epochs", "save_every", "batch_size", "sample_rate", mode="before")
    @classmethod
    def _check_int_not_bool(cls, v: Any, info: Any) -> Any:
        return reject_bool_num(v, name=str(info.field_name))


@dataclass
class _ResolvedSourceInput:
    source_path: Path | None = None
    drive_source_file_id: str = ""
    drive_source_ext: str = ".m4a"
    ensure_local_source_fn: Callable[[], Path] | None = None


@dataclass
class _ResolvedVoiceAsset:
    pth_path: Path | None = None
    index_path: Path | None = None
    drive_pth_file_id: str = ""
    drive_index_file_id: str = ""
    ensure_local_model_fn: Callable[[], tuple[Path, Path]] | None = None
    ref_audio_path: Path | None = None
    drive_ref_audio_file_id: str = ""
    drive_ref_audio_ext: str = ".wav"
    effective_ref_name: str = ""
    ensure_local_ref_fn: Callable[[], Path] | None = None


@dataclass
class _WeightCacheContext:
    folder_id: str = ""
    weights_file_id: str = ""
    weights_sha256: str = ""


@dataclass
class _AssembledCoverOutput:
    engine_used: str
    digest: str
    byte_size: int
    duration_ms: int
    drive_chorus_id: str
    drive_full_id: str
    candidates: list[dict[str, Any]]


def _resolve_drive_token(
    ctx: WorkerJobContext,
    drive_ctx: Any,
    runner: Callable[..., Any],
) -> tuple[str, bool]:
    """Return `(ephemeral_drive_token, token_fallback)` for Tier-1 direct Drive transfer."""
    if not (ctx.config.drive_direct_enabled and _runner_accepts_direct_drive(runner)):
        return "", False
    drive_token = drive_ctx.access_token
    if not drive_token:
        return "", True
    return drive_token, False


def _resolve_weight_cache_context(
    ctx: WorkerJobContext,
    drive_ctx: Any,
    drive: Any,
    drive_token: str,
) -> _WeightCacheContext:
    """Resolve and verify version-keyed weight cache metadata from `dispatch_context`."""
    if not (ctx.config.cache_enabled and drive_token):
        return _WeightCacheContext()
    cache_folder_id = drive_ctx.folders.cache
    cache_weights_file_id = drive_ctx.files.cache_weights_file_id if cache_folder_id else ""
    cache_weights_sha256 = drive_ctx.files.cache_weights_sha256 if cache_weights_file_id else ""
    if cache_weights_file_id:
        try:
            drive.verify_file_in_folders(cache_weights_file_id, allowed_roles=("cache",))
        except EphemeralDriveError:
            cache_weights_file_id = ""
            cache_weights_sha256 = ""
    return _WeightCacheContext(
        folder_id=cache_folder_id,
        weights_file_id=cache_weights_file_id,
        weights_sha256=cache_weights_sha256,
    )


def _build_acceleration_stats(
    pipe_res: dict[str, Any],
    *,
    drive_outputs: Any,
    token_fallback: bool,
    warm_reused: bool,
    force_warm_reused: bool = False,
) -> dict[str, Any]:
    raw_accel = pipe_res.get("acceleration")
    accel = dict(raw_accel) if isinstance(raw_accel, dict) else {}
    accel.setdefault("drive_direct", bool(drive_outputs))
    accel["drive_direct_fallback"] = bool(accel.get("drive_direct_fallback") or token_fallback)
    if force_warm_reused:
        accel["warm_reused"] = warm_reused
    else:
        accel.setdefault("warm_reused", warm_reused)
    accel.setdefault("weight_cache_hit", None)
    accel.setdefault("weight_cache_written", False)
    accel.setdefault("venv_cache_hit", None)
    accel.setdefault("venv_cache_written", False)
    return accel


def _select_primary_candidate(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    succeeded = [c for c in candidates if c.get("status") == "succeeded"]
    if not succeeded:
        return None
    return next(
        (c for pref in CANDIDATE_PRIORITY for c in succeeded if c.get("engine") == pref),
        succeeded[0],
    )


def _upload_local_cover_pair(
    drive: Any,
    *,
    slug: str,
    title: str,
    engine: str,
    chorus_mp3: Path,
    full_mp3: Path,
    fallback_duration_sec: float,
    include_engine_in_name: bool,
) -> dict[str, Any]:
    """Upload a local chorus + optional full MP3 pair to the authorized `songs` folder."""
    chorus_bytes = chorus_mp3.read_bytes()
    digest = _sha256_bytes(chorus_bytes)
    byte_size = len(chorus_bytes)
    duration_ms = _probe_audio_duration_ms(chorus_mp3, fallback_duration_sec)
    prefix = f"{slug}_{engine}_{digest[:8]}" if include_engine_in_name else f"{slug}_{digest[:8]}"
    chorus_name = f"{prefix}_chorus.mp3"
    full_name = f"{prefix}_full.mp3"

    chorus_up = drive.upload_file(
        "songs",
        chorus_mp3,
        drive_name=chorus_name,
        mime_type="audio/mpeg",
        replace_existing=True,
        app_properties={"song_title": title[:80], "kind": "chorus", "engine": engine},
    )
    drive_full_id = ""
    full_byte_size = 0
    if full_mp3.is_file():
        full_byte_size = full_mp3.stat().st_size
        full_up = drive.upload_file(
            "songs",
            full_mp3,
            drive_name=full_name,
            mime_type="audio/mpeg",
            replace_existing=True,
            app_properties={"song_title": title[:80], "kind": "full", "engine": engine},
        )
        drive_full_id = str(full_up["file_id"])

    return {
        "digest": digest,
        "byte_size": byte_size,
        "full_byte_size": full_byte_size,
        "duration_ms": duration_ms,
        "drive_chorus_id": str(chorus_up["file_id"]),
        "drive_full_id": drive_full_id,
        "chorus_filename": chorus_name,
        "full_filename": full_name if drive_full_id else "",
    }


def _has_valid_direct_chorus(chorus_out: Any) -> bool:
    return (
        isinstance(chorus_out, dict)
        and bool(chorus_out.get("file_id"))
        and bool(chorus_out.get("sha256"))
        and int(chorus_out.get("size") or 0) > 0
    )


class RvcCoverHandler(JobHandler):
    """Colab GPU handler for dual-engine SVC / RVC cover generation with 3-tier acceleration."""

    job_type = "rvc_cover"
    payload_model = RvcCoverPayload
    allow_warm_keepalive = True
    allowed_error_codes = frozenset(
        {
            "song_source_required",
            "source_not_found",
            "model_not_found",
            "ref_voice_not_found",
            "svc_all_engines_failed",
        }
    )

    def validate_payload(self, payload: dict[str, Any]) -> RvcCoverPayload:
        if not isinstance(payload, dict):
            raise JobValidationError("colab_invalid_job", "payload must be an object")
        parsed = RvcCoverPayload.model_validate(payload)
        if parsed.auto_search or (not parsed.inbox_file_id and not parsed.inbox_filename):
            raise JobValidationError("song_source_required")
        return parsed

    @staticmethod
    def _resolve_inbox_source(
        payload: RvcCoverPayload,
        drive_ctx: Any,
        drive: Any,
        source_dir: Path,
        drive_token: str,
    ) -> _ResolvedSourceInput:
        ctx_inbox_id = drive_ctx.files.inbox_file_id
        if payload.inbox_file_id and ctx_inbox_id and payload.inbox_file_id != ctx_inbox_id:
            raise EphemeralDriveError(
                "drive_file_outside_scope",
                "Payload inbox_file_id does not match authorized dispatch_context",
            )
        resolved_inbox_id = ctx_inbox_id or payload.inbox_file_id
        resolved_inbox_name = drive_ctx.files.inbox_name or payload.inbox_filename
        if not resolved_inbox_id:
            raise EphemeralDriveError(
                "source_not_found",
                "Inbox file ID was not resolved in dispatch_context",
            )
        inbox_meta = drive.verify_file_in_folders(resolved_inbox_id, allowed_roles=("inbox",))
        effective_inbox_name = (
            resolved_inbox_name or str(inbox_meta.get("name") or "") or "source.m4a"
        )
        drive_source_ext = Path(effective_inbox_name).suffix or ".m4a"

        def _dl_inbox_local() -> Path:
            return drive.download_file(
                resolved_inbox_id,
                source_dir / f"inbox_source{drive_source_ext}",
                allowed_roles=("inbox",),
            )

        if drive_token:
            return _ResolvedSourceInput(
                drive_source_file_id=resolved_inbox_id,
                drive_source_ext=drive_source_ext,
                ensure_local_source_fn=_dl_inbox_local,
            )
        return _ResolvedSourceInput(
            source_path=_dl_inbox_local(),
            drive_source_ext=drive_source_ext,
        )

    @staticmethod
    def _resolve_rvc_model_asset(
        ctx: WorkerJobContext,
        payload: RvcCoverPayload,
        drive_ctx: Any,
        drive: Any,
        tmp_models_dir: Path,
        drive_token: str,
    ) -> _ResolvedVoiceAsset:
        ctx_pth_id = drive_ctx.files.pth_file_id
        ctx_index_id = drive_ctx.files.index_file_id
        if ctx_pth_id and ctx_index_id:
            drive.verify_file_in_folders(ctx_pth_id, allowed_roles=("models",))
            drive.verify_file_in_folders(ctx_index_id, allowed_roles=("models",))

            def _dl_model_local() -> tuple[Path, Path]:
                pth_dst = drive.download_file(
                    ctx_pth_id,
                    tmp_models_dir / f"{payload.model_name}.pth",
                    allowed_roles=("models",),
                )
                idx_dst = drive.download_file(
                    ctx_index_id,
                    tmp_models_dir / f"{payload.model_name}.index",
                    allowed_roles=("models",),
                )
                return pth_dst, idx_dst

            if drive_token:
                return _ResolvedVoiceAsset(
                    drive_pth_file_id=ctx_pth_id,
                    drive_index_file_id=ctx_index_id,
                    ensure_local_model_fn=_dl_model_local,
                )
            pth_path, index_path = _dl_model_local()
            return _ResolvedVoiceAsset(pth_path=pth_path, index_path=index_path)

        model_subdir = ctx.config.model_dir / payload.model_name
        local_pth = model_subdir / f"{payload.model_name}.pth"
        local_idx = model_subdir / f"{payload.model_name}.index"
        if local_pth.is_file() and local_idx.is_file():
            return _ResolvedVoiceAsset(pth_path=local_pth, index_path=local_idx)
        raise EphemeralDriveError(
            "model_not_found",
            f"Model files not found for {payload.model_name}",
        )

    @staticmethod
    def _resolve_svc_ref_asset(
        ctx: WorkerJobContext,
        payload: RvcCoverPayload,
        drive_ctx: Any,
        drive: Any,
        tmp_models_dir: Path,
        drive_token: str,
    ) -> _ResolvedVoiceAsset:
        ctx_ref_id = drive_ctx.files.ref_audio_file_id
        if payload.ref_audio_file_id and ctx_ref_id and payload.ref_audio_file_id != ctx_ref_id:
            raise EphemeralDriveError(
                "drive_file_outside_scope",
                "Payload ref_audio_file_id does not match authorized dispatch_context",
            )
        resolved_ref_id = ctx_ref_id or payload.ref_audio_file_id
        resolved_ref_name = drive_ctx.files.ref_audio_name or payload.ref_voice

        if resolved_ref_id:
            ref_meta = drive.verify_file_in_folders(resolved_ref_id, allowed_roles=("models",))
            effective_ref_name = (
                resolved_ref_name or str(ref_meta.get("name") or "") or "hakimi_ref.wav"
            )
            drive_ref_audio_ext = Path(effective_ref_name).suffix.lower() or ".wav"

            def _dl_ref_local() -> Path:
                return drive.download_file(
                    resolved_ref_id,
                    tmp_models_dir / f"hakimi_ref{drive_ref_audio_ext}",
                    allowed_roles=("models",),
                )

            if drive_token:
                return _ResolvedVoiceAsset(
                    drive_ref_audio_file_id=resolved_ref_id,
                    drive_ref_audio_ext=drive_ref_audio_ext,
                    effective_ref_name=effective_ref_name,
                    ensure_local_ref_fn=_dl_ref_local,
                )
            return _ResolvedVoiceAsset(
                ref_audio_path=_dl_ref_local(),
                drive_ref_audio_ext=drive_ref_audio_ext,
                effective_ref_name=effective_ref_name,
            )

        local_ref = _find_local_ref_voice(
            ctx.config.model_dir, payload.ref_voice, payload.model_name
        )
        if local_ref is not None:
            return _ResolvedVoiceAsset(ref_audio_path=local_ref, effective_ref_name=local_ref.name)
        raise EphemeralDriveError(
            "ref_voice_not_found",
            "Zero-shot reference voice audio not found in models/",
        )

    def _resolve_voice_asset(
        self,
        ctx: WorkerJobContext,
        payload: RvcCoverPayload,
        drive_ctx: Any,
        drive: Any,
        tmp_models_dir: Path,
        drive_token: str,
    ) -> _ResolvedVoiceAsset:
        if payload.engine == "rvc":
            return self._resolve_rvc_model_asset(
                ctx, payload, drive_ctx, drive, tmp_models_dir, drive_token
            )
        return self._resolve_svc_ref_asset(
            ctx, payload, drive_ctx, drive, tmp_models_dir, drive_token
        )

    @staticmethod
    def _build_runner_kwargs(
        ctx: WorkerJobContext,
        payload: RvcCoverPayload,
        *,
        slug: str,
        songs_folder_id: str,
        cover_dir: Path,
        drive_token: str,
        source: _ResolvedSourceInput,
        voice: _ResolvedVoiceAsset,
        cache_meta: _WeightCacheContext,
        warm_claim: Any,
        want_keep_warm: bool,
    ) -> dict[str, Any]:
        return {
            "session": ctx.session_name,
            "gpu_spec": ",".join(ctx.gpu_candidates),
            "source_path": source.source_path,
            "pth_path": voice.pth_path,
            "index_path": voice.index_path,
            "ref_audio_path": voice.ref_audio_path,
            "cover_dir": cover_dir,
            "engine": payload.engine,
            "svc_steps": payload.svc_steps,
            "model_name": payload.model_name,
            "pitch": payload.pitch,
            "index_rate": payload.index_rate,
            "protect": payload.protect,
            "volume_envelope": payload.volume_envelope,
            "backing_gain_db": payload.backing_gain_db,
            "skip_backing": payload.skip_backing,
            "skip_dereverb": payload.skip_dereverb,
            "start_sec": payload.start_sec,
            "duration_sec": payload.duration_sec,
            "chorus_anchor": payload.chorus_anchor,
            "fallback_start_sec": payload.fallback_start_sec,
            "ensure_local_source_fn": source.ensure_local_source_fn,
            "ensure_local_model_fn": voice.ensure_local_model_fn,
            "ensure_local_ref_fn": voice.ensure_local_ref_fn,
            "drive_access_token": drive_token,
            "drive_source_file_id": source.drive_source_file_id,
            "drive_source_ext": source.drive_source_ext,
            "drive_pth_file_id": voice.drive_pth_file_id,
            "drive_index_file_id": voice.drive_index_file_id,
            "drive_ref_audio_file_id": voice.drive_ref_audio_file_id,
            "drive_ref_audio_ext": voice.drive_ref_audio_ext,
            # colab_rvc.run_cover_pipeline parameter name for direct songs/ output folder
            "drive_songs_folder_id": songs_folder_id if drive_token else "",
            "cover_prefix": slug,
            "song_title": payload.title[:80],
            "cache_folder_id": cache_meta.folder_id,
            "cache_weights_file_id": cache_meta.weights_file_id,
            "cache_weights_sha256": cache_meta.weights_sha256,
            "cache_venv_enabled": ctx.config.cache_venv_enabled,
            "cache_writeback": ctx.config.cache_writeback,
            "reuse_session": warm_claim.reused,
            "reused_gpu": warm_claim.gpu,
            "reused_setup_ready": warm_claim.setup_ready,
            "reused_sep_ready": warm_claim.sep_ready if warm_claim.reused else None,
            "reused_svc_ready": warm_claim.svc_ready if warm_claim.reused else None,
            "reused_rvc_ready": warm_claim.rvc_ready if warm_claim.reused else None,
            "keep_session_on_success": want_keep_warm,
            "cancel_event": ctx.cancel_event,
            "deadline_monotonic": ctx.deadline_monotonic(),
        }

    @staticmethod
    def _execute_cover_runner(
        ctx: WorkerJobContext,
        cover_runner: Callable[..., dict[str, Any]],
        runner_kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        if ctx.is_cancelled():
            raise RuntimeError("cancelled")
        try:
            return cover_runner(**_filter_runner_kwargs(cover_runner, runner_kwargs))
        except RuntimeError as exc:
            if "svc_all_engines_failed:" in str(exc):
                raise EphemeralDriveError("svc_all_engines_failed", str(exc)) from None
            raise

    @staticmethod
    def _assemble_direct_outputs(
        payload: RvcCoverPayload,
        meta: dict[str, Any],
        drive_outputs: dict[str, Any],
        *,
        engine_used: str,
    ) -> _AssembledCoverOutput:
        chorus_out = drive_outputs["chorus"]
        full_out = drive_outputs.get("full") if isinstance(drive_outputs.get("full"), dict) else {}
        direct_cands = drive_outputs.get("candidates")
        duration_ms = int(
            chorus_out.get("duration_ms")
            or round(float(meta.get("chorus_duration_sec", payload.duration_sec)) * 1000.0)
        )
        if isinstance(direct_cands, list) and direct_cands:
            candidates = [
                _normalize_candidate_entry(c) for c in direct_cands if isinstance(c, dict)
            ]
        elif isinstance(meta.get("candidates"), list) and meta["candidates"]:
            candidates = [
                _normalize_candidate_entry(c) for c in meta["candidates"] if isinstance(c, dict)
            ]
        else:
            candidates = [
                _normalize_candidate_entry(
                    {
                        "key": engine_used,
                        "engine": engine_used,
                        "status": "succeeded",
                        "digest": str(chorus_out["sha256"]),
                        "byte_size": int(chorus_out["size"]),
                        "full_byte_size": int(full_out.get("size") or 0),
                        "duration_ms": duration_ms,
                        "drive_chorus_id": str(chorus_out["file_id"]),
                        "drive_full_id": str(full_out.get("file_id") or ""),
                        "chorus_filename": str(chorus_out.get("name") or ""),
                        "full_filename": str(full_out.get("name") or ""),
                        "loudness_gain_db": float(meta.get("loudness_gain_db") or 0.0),
                    }
                )
            ]
        return _AssembledCoverOutput(
            engine_used=engine_used,
            digest=str(chorus_out["sha256"]),
            byte_size=int(chorus_out["size"]),
            duration_ms=duration_ms,
            drive_chorus_id=str(chorus_out["file_id"]),
            drive_full_id=str(full_out.get("file_id") or ""),
            candidates=candidates,
        )

    @staticmethod
    def _assemble_fallback_outputs(
        drive: Any,
        payload: RvcCoverPayload,
        slug: str,
        meta: dict[str, Any],
        pipe_res: dict[str, Any],
        *,
        engine_used: str,
    ) -> _AssembledCoverOutput:
        fallback_dur = float(meta.get("chorus_duration_sec", payload.duration_sec))
        cand_files = pipe_res.get("candidate_files")
        meta_cands = meta.get("candidates")
        if (
            isinstance(cand_files, dict)
            and cand_files
            and isinstance(meta_cands, list)
            and meta_cands
        ):
            single_legacy_rvc = (
                len(meta_cands) == 1 and str(meta_cands[0].get("engine") or "") == "rvc"
            )
            candidates: list[dict[str, Any]] = []
            for raw_cand in meta_cands:
                if not isinstance(raw_cand, dict):
                    continue
                norm = _normalize_candidate_entry(raw_cand)
                if norm["status"] != "succeeded":
                    candidates.append(norm)
                    continue
                eng = norm["engine"]
                file_pair = cand_files.get(eng) or {}
                uploaded = _upload_local_cover_pair(
                    drive,
                    slug=slug,
                    title=payload.title,
                    engine=eng,
                    chorus_mp3=Path(file_pair.get("chorus_mp3") or pipe_res["chorus_mp3"]),
                    full_mp3=Path(file_pair.get("full_mp3") or pipe_res["full_mp3"]),
                    fallback_duration_sec=fallback_dur,
                    include_engine_in_name=not single_legacy_rvc,
                )
                norm.update(uploaded)
                candidates.append(norm)

            primary = _select_primary_candidate(candidates)
            if primary is None:
                raise EphemeralDriveError(
                    "svc_all_engines_failed", "No succeeded cover candidate available"
                )
            return _AssembledCoverOutput(
                engine_used=primary["engine"],
                digest=primary["digest"],
                byte_size=primary["byte_size"],
                duration_ms=primary["duration_ms"],
                drive_chorus_id=primary["drive_chorus_id"],
                drive_full_id=primary["drive_full_id"],
                candidates=candidates,
            )

        uploaded = _upload_local_cover_pair(
            drive,
            slug=slug,
            title=payload.title,
            engine=engine_used,
            chorus_mp3=Path(pipe_res["chorus_mp3"]),
            full_mp3=Path(pipe_res["full_mp3"]),
            fallback_duration_sec=fallback_dur,
            include_engine_in_name=False,
        )
        candidate = _normalize_candidate_entry(
            {
                "key": engine_used,
                "engine": engine_used,
                "status": "succeeded",
                "loudness_gain_db": float(meta.get("loudness_gain_db") or 0.0),
                **uploaded,
            }
        )
        return _AssembledCoverOutput(
            engine_used=engine_used,
            digest=uploaded["digest"],
            byte_size=uploaded["byte_size"],
            duration_ms=uploaded["duration_ms"],
            drive_chorus_id=uploaded["drive_chorus_id"],
            drive_full_id=uploaded["drive_full_id"],
            candidates=[candidate],
        )

    def _assemble_cover_result(
        self,
        drive: Any,
        payload: RvcCoverPayload,
        slug: str,
        pipe_res: dict[str, Any],
        *,
        effective_ref_name: str,
        token_fallback: bool,
        warm_reused: bool,
    ) -> dict[str, Any]:
        meta = dict(pipe_res.get("meta") or {})
        drive_outputs = pipe_res.get("drive_outputs")
        default_eng = "yingmusic_svc" if payload.engine == "dual" else payload.engine
        engine_used = str(meta.get("engine_used") or default_eng)

        if isinstance(drive_outputs, dict) and _has_valid_direct_chorus(
            drive_outputs.get("chorus")
        ):
            assembled = self._assemble_direct_outputs(
                payload, meta, drive_outputs, engine_used=engine_used
            )
        else:
            assembled = self._assemble_fallback_outputs(
                drive, payload, slug, meta, pipe_res, engine_used=engine_used
            )

        primary_final = _select_primary_candidate(assembled.candidates)
        if primary_final is not None:
            assembled.engine_used = primary_final["engine"]
            if not assembled.drive_chorus_id and primary_final["drive_chorus_id"]:
                assembled.digest = primary_final["digest"]
                assembled.byte_size = primary_final["byte_size"]
                assembled.duration_ms = primary_final["duration_ms"]
                assembled.drive_chorus_id = primary_final["drive_chorus_id"]
                assembled.drive_full_id = primary_final["drive_full_id"]

        accel = _build_acceleration_stats(
            pipe_res,
            drive_outputs=drive_outputs,
            token_fallback=token_fallback,
            warm_reused=warm_reused,
        )
        return {
            "title": payload.title,
            "artist": payload.artist,
            "tags": payload.tags,
            "engine_requested": payload.engine,
            "engine_used": assembled.engine_used,
            "ref_voice": effective_ref_name or str(meta.get("ref_voice") or ""),
            "digest": assembled.digest,
            "byte_size": assembled.byte_size,
            "duration_ms": assembled.duration_ms,
            "drive_chorus_id": assembled.drive_chorus_id,
            "drive_full_id": assembled.drive_full_id,
            "chorus_start_sec": float(meta.get("chorus_start_sec", 0.0)),
            "chorus_duration_sec": float(meta.get("chorus_duration_sec", payload.duration_sec)),
            "chorus_start_reason": str(meta.get("chorus_start_reason", "")),
            "source_duration_sec": float(meta.get("source_duration_sec", 0.0)),
            "candidates": assembled.candidates,
            "acceleration": accel,
        }

    def run_sync(
        self,
        ctx: WorkerJobContext,
        parsed_payload: RvcCoverPayload,
    ) -> tuple[dict[str, Any], str]:
        payload = parsed_payload
        drive_ctx, drive = ctx.build_ephemeral_drive(required_roles=("songs",))
        songs_folder_id = drive.folder_for("songs")
        slug = colab_rvc_mod._slugify(payload.title)
        cover_runner = ctx.overrides.get("cover_runner") or colab_rvc_mod.run_cover_pipeline

        warm_claim = ctx.claim_warm_session()
        drive_token, token_fallback = _resolve_drive_token(ctx, drive_ctx, cover_runner)

        with tempfile.TemporaryDirectory(prefix=f"hakimi_job_{ctx.job_id[:8]}_") as tmp:
            tmp_dir = Path(tmp)
            source_dir = tmp_dir / "source"
            cover_dir = tmp_dir / "cover"
            tmp_models_dir = tmp_dir / "models"
            source_dir.mkdir(parents=True, exist_ok=True)
            cover_dir.mkdir(parents=True, exist_ok=True)

            source = self._resolve_inbox_source(payload, drive_ctx, drive, source_dir, drive_token)
            if ctx.is_cancelled():
                raise RuntimeError("cancelled")
            voice = self._resolve_voice_asset(
                ctx, payload, drive_ctx, drive, tmp_models_dir, drive_token
            )
            cache_meta = _resolve_weight_cache_context(ctx, drive_ctx, drive, drive_token)
            want_keep_warm = (
                ctx.can_keep_warm(warm_claim.gpu)
                if warm_claim.reused
                else any(ctx.can_keep_warm(g) for g in ctx.gpu_candidates)
            )
            runner_kwargs = self._build_runner_kwargs(
                ctx,
                payload,
                slug=slug,
                songs_folder_id=songs_folder_id,
                cover_dir=cover_dir,
                drive_token=drive_token,
                source=source,
                voice=voice,
                cache_meta=cache_meta,
                warm_claim=warm_claim,
                want_keep_warm=want_keep_warm,
            )
            pipe_res = self._execute_cover_runner(ctx, cover_runner, runner_kwargs)
            assigned_gpu = str(
                pipe_res.get("assigned_gpu") or warm_claim.gpu or ctx.gpu_candidates[0]
            )
            if pipe_res.get("session_kept"):
                ctx.park_or_stop_warm_session(assigned_gpu, prior_warm=warm_claim.entry)

            result = self._assemble_cover_result(
                drive,
                payload,
                slug,
                pipe_res,
                effective_ref_name=voice.effective_ref_name,
                token_fallback=token_fallback,
                warm_reused=warm_claim.reused,
            )
            return result, assigned_gpu


class RvcTrainHandler(JobHandler):
    """Colab GPU handler for RVC v2 voice model training."""

    job_type = "rvc_train"
    payload_model = RvcTrainPayload
    allow_warm_keepalive = False
    allowed_error_codes = frozenset({"model_not_found"})

    @staticmethod
    def _prepare_dataset_tar(
        ctx: WorkerJobContext,
        payload: RvcTrainPayload,
        dataset_builder: Callable[..., Any],
    ) -> Path:
        tar_path = ctx.config.dataset_dir / "dataset.tar.gz"
        if payload.force_dataset or not tar_path.is_file():
            if dataset_builder is colab_rvc_mod.build_dataset:
                dataset_builder(
                    dataset_dir=ctx.config.dataset_dir,
                    force=payload.force_dataset,
                    extra_dry_dir=colab_rvc_mod.EXTRA_DRY_DIR,
                    extra_songs_dir=colab_rvc_mod.EXTRA_SONGS_DIR,
                )
            else:
                dataset_builder(dataset_dir=ctx.config.dataset_dir, force=payload.force_dataset)
        return tar_path

    @staticmethod
    def _resolve_train_outputs(
        drive: Any,
        payload: RvcTrainPayload,
        pipe_res: dict[str, Any],
    ) -> tuple[str, str, str, str]:
        drive_outputs = pipe_res.get("drive_outputs")
        pth_out = drive_outputs.get("pth") if isinstance(drive_outputs, dict) else None
        idx_out = drive_outputs.get("index") if isinstance(drive_outputs, dict) else None
        if (
            isinstance(pth_out, dict)
            and isinstance(idx_out, dict)
            and pth_out.get("file_id")
            and idx_out.get("file_id")
        ):
            return (
                str(pth_out["file_id"]),
                str(idx_out["file_id"]),
                str(pth_out.get("sha256") or ""),
                str(idx_out.get("sha256") or ""),
            )
        pth_path = Path(pipe_res["pth_path"])
        idx_path = Path(pipe_res["index_path"])
        pth_up = drive.upload_file(
            "models", pth_path, drive_name=f"{payload.model_name}.pth", replace_existing=True
        )
        idx_up = drive.upload_file(
            "models", idx_path, drive_name=f"{payload.model_name}.index", replace_existing=True
        )
        return (
            str(pth_up["file_id"]),
            str(idx_up["file_id"]),
            _sha256_bytes(pth_path.read_bytes()),
            _sha256_bytes(idx_path.read_bytes()),
        )

    def run_sync(
        self,
        ctx: WorkerJobContext,
        parsed_payload: RvcTrainPayload,
    ) -> tuple[dict[str, Any], str]:
        payload = parsed_payload
        drive_ctx, drive = ctx.build_ephemeral_drive(required_roles=("models",))
        models_folder_id = drive.folder_for("models")

        dataset_builder = ctx.overrides.get("dataset_builder") or colab_rvc_mod.build_dataset
        train_runner = ctx.overrides.get("train_runner") or colab_rvc_mod.run_train_pipeline

        ctx.drain_warm_sessions()
        if ctx.is_cancelled():
            raise RuntimeError("cancelled")

        tar_path = self._prepare_dataset_tar(ctx, payload, dataset_builder)
        drive_token, token_fallback = _resolve_drive_token(ctx, drive_ctx, train_runner)
        cache_meta = _resolve_weight_cache_context(ctx, drive_ctx, drive, drive_token)

        train_kwargs: dict[str, Any] = {
            "session": ctx.session_name,
            "gpu_spec": ",".join(ctx.gpu_candidates),
            "dataset_tar": tar_path,
            "model_name": payload.model_name,
            "epochs": payload.epochs,
            "save_every": payload.save_every,
            "batch_size": payload.batch_size,
            "sample_rate": payload.sample_rate,
            "model_dir": ctx.config.model_dir / payload.model_name,
            "drive_access_token": drive_token,
            "drive_models_folder_id": models_folder_id if drive_token else "",
            "cache_folder_id": cache_meta.folder_id,
            "cache_weights_file_id": cache_meta.weights_file_id,
            "cache_weights_sha256": cache_meta.weights_sha256,
            "cache_venv_enabled": ctx.config.cache_venv_enabled,
            "cache_writeback": ctx.config.cache_writeback,
            "cancel_event": ctx.cancel_event,
        }
        if ctx.is_cancelled():
            raise RuntimeError("cancelled")
        pipe_res = train_runner(**_filter_runner_kwargs(train_runner, train_kwargs))
        drive_pth_id, drive_index_id, pth_sha256, index_sha256 = self._resolve_train_outputs(
            drive, payload, pipe_res
        )
        accel = _build_acceleration_stats(
            pipe_res,
            drive_outputs=pipe_res.get("drive_outputs"),
            token_fallback=token_fallback,
            warm_reused=False,
            force_warm_reused=True,
        )
        result = {
            "model_name": payload.model_name,
            "drive_pth_id": drive_pth_id,
            "drive_index_id": drive_index_id,
            "pth_sha256": pth_sha256,
            "index_sha256": index_sha256,
            "acceleration": accel,
        }
        return result, str(pipe_res.get("assigned_gpu") or ctx.gpu_candidates[0])


register_job_handler(RvcCoverHandler(), replace=True)
register_job_handler(RvcTrainHandler(), replace=True)

__all__ = [
    "DEFAULT_BACKING_GAIN_DB",
    "MIN_BACKING_GAIN_DB",
    "MAX_BACKING_GAIN_DB",
    "DEFAULT_VOLUME_ENVELOPE",
    "DEFAULT_SKIP_DEREVERB",
    "RVC_DEFAULT_PARAMS",
    "CoverEngine",
    "CANDIDATE_PRIORITY",
    "RvcCoverPayload",
    "RvcTrainPayload",
    "RvcCoverHandler",
    "RvcTrainHandler",
]
