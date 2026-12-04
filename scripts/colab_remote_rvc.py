"""Remote worker executed on a Google Colab GPU VM via `google-colab-cli`.

Designed to be self-contained (stdlib-only) and runnable both via:
  1) `colab exec --env HAKIMI_COLAB_ACTION=<action> ... -f scripts/colab_remote_rvc.py`
  2) Direct Python invocation with CLI subcommands (for local unit tests).
"""

from __future__ import annotations

import argparse
import array
import email.utils
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_APPLIO_DIR = Path("/content/Applio")
DEFAULT_RVC_VENV = Path("/content/rvc-venv")
DEFAULT_SEP_VENV = Path("/content/sep-venv")
DEFAULT_SVC_VENV = Path("/content/svc-venv")
DEFAULT_SEED_VC_DIR = Path("/content/seed-vc")
DEFAULT_YINGMUSIC_DIR = Path("/content/YingMusic-SVC")
DEFAULT_SVC_HF_CACHE = Path("/content/svc-hf-cache")
DEFAULT_SEP_MODELS_DIR = Path("/tmp/audio-separator-models")
DEFAULT_WORK_DIR = Path("/content/work")
DEFAULT_OUT_DIR = Path("/content/out")
DEFAULT_CHUNKS_DIR = Path("/content/out_chunks")
SETUP_MARKER = Path("/content/.hakimi_setup_done")
SEP_SETUP_MARKER = Path("/content/.hakimi_sep_setup_done")
SVC_SETUP_MARKER = Path("/content/.hakimi_svc_setup_done")

VALID_COVER_ENGINES: tuple[str, ...] = ("dual", "yingmusic_svc", "seed_vc", "rvc")
DUAL_ENGINE_ORDER: tuple[str, ...] = ("yingmusic_svc", "seed_vc")
CANDIDATE_PRIORITY: tuple[str, ...] = ("yingmusic_svc", "seed_vc", "rvc")
DEFAULT_COVER_ENGINE = "dual"
DEFAULT_SVC_STEPS = 35
MIN_SVC_STEPS = 10
MAX_SVC_STEPS = 100
DEFAULT_SVC_CFG = 0.7
DEFAULT_VOLUME_ENVELOPE = 0.25
DEFAULT_SKIP_DEREVERB = False
RVC_DEFAULT_PARAMS: dict[str, Any] = {
    "volume_envelope": DEFAULT_VOLUME_ENVELOPE,
    "skip_dereverb": DEFAULT_SKIP_DEREVERB,
    "index_rate": 0.15,
    "protect": 0.42,
    "backing_gain_db": -14.0,
    "skip_backing": True,
    "f0_method": "rmvpe",
}
SVC_BLACKWELL_TORCH_INDEX_URL = "https://download.pytorch.org/whl/cu128"
SVC_BLACKWELL_TORCH_PACKAGES: tuple[str, ...] = (
    "torch==2.8.0",
    "torchaudio==2.8.0",
)
DUAL_UPLOAD_RESERVE_SEC = 180.0
DUAL_SECOND_ENGINE_MIN_BUDGET_SEC = 120.0
DUAL_SECOND_ENGINE_TIME_FACTOR = 0.85
POST_COVER_CACHE_MIN_BUDGET_SEC = 600.0
_GZIP_FALLBACK_MAX_BYTES = 64 * 1024 * 1024

SVC_PIP_PACKAGES: tuple[str, ...] = (
    "torch==2.5.1",
    "torchaudio==2.5.1",
    "numpy<2.2",
    "scipy",
    "soundfile",
    "librosa",
    "pydub",
    "pyyaml",
    "munch==4.0.0",
    "einops==0.8.0",
    "accelerate",
    "huggingface_hub>=0.28.1,<1.0",
    "transformers==4.46.3",
    "descript-audio-codec==1.0.0",
    "hydra-core",
    "rotary-embedding-torch",
    "beartype",
    "tqdm",
    "matplotlib",
    "pyloudnorm",
)

WEIGHT_CACHE_SCHEMA_VERSION = "v1"
VENV_CACHE_SCHEMA_VERSION = "v1"
_WEIGHT_CACHE_EXTS = frozenset(
    {".ckpt", ".onnx", ".pth", ".pt", ".bin", ".safetensors", ".yaml", ".yml", ".json", ".th"}
)
_ALLOWED_VENV_ABS_PYTHON_RE = re.compile(
    r"^(?:/usr/bin|/usr/local/bin|/opt/conda/bin)/python(?:\d+(?:\.\d+)?)?$"
    r"|^/root/\.local/share/uv/python/[A-Za-z0-9._-]+/bin/python(?:\d+(?:\.\d+)?)?$"
)

PRIMARY_SEP_MODELS = (
    "model_bs_roformer_ep_317_sdr_12.9755.ckpt",
    "UVR-MDX-NET-Inst_HQ_3.onnx",
)
KARAOKE_SEP_MODELS = ("mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt",)
DEREVERB_MODELS = (
    "dereverb_mel_band_roformer_less_aggressive_anvuew_sdr_18.8050.ckpt",
    "dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt",
    "UVR-DeEcho-DeReverb.pth",
)
SVC_WEIGHT_MODELS = (
    "GiantAILab/YingMusic-SVC:YingMusic-SVC-full.pt",
    "Plachtaa/Seed-VC:DiT_uvit_tat_xlsr_ema",
)
DEREVERB_MODEL = DEREVERB_MODELS[0]
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_DRIVE_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
_DRIVE_MAX_RETRIES = 3
_DRIVE_RETRY_BASE_SEC = 0.5
_DRIVE_RETRY_MAX_SEC = 8.0
SUPPORTED_AUDIO_EXTS = frozenset({".wav", ".flac", ".mp3", ".m4a", ".ogg", ".opus"})
MAX_CHORUS_BYTES = 1_750_000
DEFAULT_BACKING_GAIN_DB = -14.0
MIN_BACKING_GAIN_DB = -24.0
MAX_BACKING_GAIN_DB = -6.0
STATUS_PREFIX = "__HAKIMI_COLAB_STATUS__="
DRIVE_OUTPUTS_PREFIX = "__HAKIMI_DRIVE_OUTPUTS__="
DRIVE_DIRECT_ERROR_PREFIX = "__HAKIMI_DRIVE_DIRECT_ERROR__="
CACHE_STATUS_PREFIX = "__HAKIMI_CACHE_STATUS__="

_OAUTH_TOKEN_RE = re.compile(r"(?:ya29\.[A-Za-z0-9._-]+|1//[A-Za-z0-9._-]+)")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")
_ACTIVE_SECRETS: set[str] = set()

_TRAD_TO_SIMP = str.maketrans(
    "愛淚夢聲憶雲風裏這麼為說還點樣覺過來時間對會沒開關氣離聽見給讓頭臉邊難誰錯變濕積儲記",
    "爱泪梦声忆云风里这么为说还点样觉过来时间对会没开关气离听见给让头脸边难谁错变湿积储记",
)


def scrub_secrets(text: Any) -> str:
    """Redact active short-lived tokens and Google OAuth patterns from logs/errors."""
    out = str(text or "")
    out = _OAUTH_TOKEN_RE.sub("[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    for sec in sorted((s for s in _ACTIVE_SECRETS if len(s) >= 6), key=len, reverse=True):
        out = out.replace(sec, "[REDACTED]")
    return out


def log(msg: str) -> None:
    print(f"[hakimi-colab] {scrub_secrets(msg)}", flush=True)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def split_file(input_path: Path, chunk_dir: Path, chunk_mb: int = 6) -> dict[str, Any]:
    """Split a file into sequential parts with a SHA-256 manifest."""
    if not input_path.is_file():
        raise FileNotFoundError(f"Input file not found for split: {input_path}")
    chunk_bytes = max(1, int(chunk_mb)) * 1024 * 1024
    if chunk_dir.exists():
        shutil.rmtree(chunk_dir)
    chunk_dir.mkdir(parents=True, exist_ok=True)

    chunks: list[str] = []
    total_size = input_path.stat().st_size
    digest = hashlib.sha256()
    with input_path.open("rb") as src:
        idx = 0
        while True:
            data = src.read(chunk_bytes)
            if not data:
                break
            digest.update(data)
            part_name = f"part_{idx:03d}"
            (chunk_dir / part_name).write_bytes(data)
            chunks.append(part_name)
            idx += 1

    if not chunks:
        part_name = "part_000"
        (chunk_dir / part_name).write_bytes(b"")
        chunks.append(part_name)

    manifest = {
        "filename": input_path.name,
        "size": total_size,
        "sha256": digest.hexdigest(),
        "chunks": chunks,
    }
    (chunk_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2),
        encoding="utf-8",
    )
    log(f"Split {input_path.name} ({total_size} B) into {len(chunks)} chunk(s) at {chunk_dir}")
    return manifest


def reassemble_chunks(
    chunk_dir: Path,
    output_path: Path,
    expected_sha256: str = "",
    *,
    remove_chunks: bool = True,
) -> Path:
    """Reassemble `part_XXX` files into `output_path` and verify SHA-256."""
    if not chunk_dir.is_dir():
        raise FileNotFoundError(f"Chunk directory not found: {chunk_dir}")
    part_files = sorted(
        p for p in chunk_dir.iterdir() if p.is_file() and p.name.startswith("part_")
    )
    if not part_files:
        raise FileNotFoundError(f"No chunk parts found in {chunk_dir}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    digest = hashlib.sha256()
    with tmp_path.open("wb") as dst:
        for part in part_files:
            with part.open("rb") as src:
                while buf := src.read(1024 * 1024):
                    digest.update(buf)
                    dst.write(buf)

    actual = digest.hexdigest()
    if expected_sha256 and actual.lower() != expected_sha256.strip().lower():
        tmp_path.unlink(missing_ok=True)
        raise ValueError(
            f"SHA-256 mismatch for {output_path}: expected {expected_sha256}, got {actual}"
        )

    tmp_path.replace(output_path)
    if remove_chunks:
        shutil.rmtree(chunk_dir, ignore_errors=True)
    log(f"Reassembled {output_path} ({output_path.stat().st_size} B, sha256={actual[:12]}...)")
    return output_path


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    merged_env.pop("HAKIMI_DRIVE_ACCESS_TOKEN", None)
    merged_env.setdefault("PYTHONUNBUFFERED", "1")
    merged_env["MPLBACKEND"] = "Agg"
    if env:
        merged_env.update(env)
        merged_env.pop("HAKIMI_DRIVE_ACCESS_TOKEN", None)
    log(f"$ {' '.join(cmd)}")
    if capture:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=merged_env,
            text=True,
            errors="replace",
            capture_output=True,
            check=check,
        )
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        lines.append(line)
    rc = proc.wait()
    output = "".join(lines)
    if check and rc != 0:
        raise subprocess.CalledProcessError(rc, cmd, output=output)
    return subprocess.CompletedProcess(cmd, rc, stdout=output, stderr="")


def _find_uv() -> str:
    for candidate in (
        shutil.which("uv"),
        str(Path.home() / ".local" / "bin" / "uv"),
        str(Path.home() / ".cargo" / "bin" / "uv"),
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return ""


def _ensure_uv() -> str:
    uv_bin = _find_uv()
    if uv_bin:
        return uv_bin
    log("Installing uv...")
    proc = _run(
        ["bash", "-lc", "curl -LsSf https://astral.sh/uv/install.sh | sh"],
        check=False,
    )
    if proc.returncode == 0:
        uv_bin = _find_uv()
        if uv_bin:
            return uv_bin
    _run([sys.executable, "-m", "pip", "install", "-q", "uv"])
    uv_bin = _find_uv()
    if not uv_bin:
        raise RuntimeError("Failed to install uv on Colab runtime")
    return uv_bin


def _ensure_ffmpeg() -> None:
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return
    log("Installing ffmpeg via apt-get...")
    _run(["apt-get", "update", "-qq"])
    _run(["apt-get", "install", "-y", "-qq", "ffmpeg"])


def _ensure_svc_system_deps() -> None:
    """Ensure ffmpeg, sox, git, and zstd are installed for 44.1 kHz SVC engines."""
    if (
        shutil.which("ffmpeg")
        and shutil.which("ffprobe")
        and shutil.which("sox")
        and shutil.which("git")
        and shutil.which("zstd")
    ):
        return
    log("Installing ffmpeg/sox/git/zstd via apt-get for SVC runtime...")
    _run(["apt-get", "update", "-qq"])
    _run(["apt-get", "install", "-y", "-qq", "ffmpeg", "sox", "libsox-fmt-all", "git", "zstd"])


def _link_shared_hf_cache(repo_dir: Path, shared_cache_dir: Path) -> None:
    """Symlink `<repo>/checkpoints/hf_cache` -> shared HF cache so SVC engines share weights."""
    shared_cache_dir.mkdir(parents=True, exist_ok=True)
    ckpt_dir = repo_dir / "checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    link_path = ckpt_dir / "hf_cache"
    if link_path.is_symlink():
        if os.readlink(link_path) == str(shared_cache_dir):
            return
        link_path.unlink()
    elif link_path.exists():
        if link_path.is_dir():
            shutil.rmtree(link_path)
        else:
            link_path.unlink()
    os.symlink(str(shared_cache_dir), str(link_path))


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise ValueError(f"Refusing symlink in dataset archive: {member.name}")
            target = (dest_root / member.name).resolve()
            if not target.is_relative_to(dest_root):
                raise ValueError(f"Unsafe path traversal in tar archive: {member.name}")
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest_root, filter="data")
        else:
            tf.extractall(dest_root)


def _epoch_from_pth_name(name: str, model_name: str) -> int:
    match = re.match(rf"^{re.escape(model_name)}_(\d+)e_\d+s\.pth$", name)
    if match:
        return int(match.group(1))
    match_alt = re.search(r"_(\d+)e(?:_|\.)", name)
    return int(match_alt.group(1)) if match_alt else -1


def find_trained_artifacts(
    logs_dir: Path,
    model_name: str,
    target_epochs: int | None = None,
) -> tuple[Path, Path | None]:
    """Locate the final exported `.pth` (excluding G_/D_/f0 checkpoints) and `.index`."""
    exp_dir = logs_dir / model_name
    search_roots = [exp_dir] if exp_dir.is_dir() else []
    weights_dir = logs_dir.parent / "assets" / "weights"
    if weights_dir.is_dir():
        search_roots.append(weights_dir)

    candidates: list[Path] = []
    for root in search_roots:
        for p in root.rglob("*.pth"):
            fname = p.name
            if fname.startswith(("G_", "D_", "f0", "pretrained")):
                continue
            if fname == f"{model_name}.pth" or fname.startswith(f"{model_name}_"):
                candidates.append(p)

    if not candidates:
        raise FileNotFoundError(
            f"No trained RVC .pth model found for '{model_name}' under {logs_dir}"
        )

    def _score(path: Path) -> tuple[int, int, float]:
        ep = _epoch_from_pth_name(path.name, model_name)
        exact = 1 if (target_epochs is not None and ep == target_epochs) else 0
        return (exact, ep, path.stat().st_mtime)

    best_pth = max(candidates, key=_score)

    index_candidates: list[Path] = []
    if exp_dir.is_dir():
        for p in exp_dir.glob("*.index"):
            if p.name.startswith("added_") or p.name == f"{model_name}.index":
                index_candidates.append(p)
        if not index_candidates:
            index_candidates = list(exp_dir.glob("*.index"))

    best_index: Path | None = None
    if index_candidates:
        best_index = max(
            index_candidates,
            key=lambda p: (
                1 if p.name.startswith("added_") else 0,
                p.stat().st_mtime,
            ),
        )
    return best_pth, best_index


def normalize_zh_text(text: str) -> str:
    """Normalize Chinese lyric snippet for simplified/traditional substring matching."""
    translated = text.translate(_TRAD_TO_SIMP)
    return re.sub(r"[\s\W_]+", "", translated).lower()


def compute_wav_rms_envelope(
    wav_path: Path,
    *,
    bin_sec: float = 1.0,
) -> tuple[list[float], float]:
    """Compute per-bin RMS vocal energy envelope from a PCM WAV without external deps."""
    with wave.open(str(wav_path), "rb") as wf:
        channels = max(1, wf.getnchannels())
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        if framerate <= 0 or nframes <= 0:
            return [], 0.0
        total_sec = nframes / float(framerate)
        frames_per_bin = max(1, int(round(framerate * max(0.25, bin_sec))))
        rms_bins: list[float] = []
        # Stride keeps pure-Python RMS fast even on long 44.1 kHz stereo stems.
        stride = max(1, (framerate * channels) // 1000)

        while True:
            raw = wf.readframes(frames_per_bin)
            if not raw:
                break
            if sampwidth == 2:
                samples = array.array("h")
                samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
                if sys.byteorder == "big":
                    samples.byteswap()
                sampled = samples[::stride]
                if not sampled:
                    rms_bins.append(0.0)
                    continue
                sq_sum = sum(float(s) * float(s) for s in sampled)
                rms_bins.append(math.sqrt(sq_sum / len(sampled)))
            elif sampwidth == 1:
                sampled_u8 = raw[::stride]
                if not sampled_u8:
                    rms_bins.append(0.0)
                    continue
                sq_sum = sum(float(b - 128) * float(b - 128) * 65536.0 for b in sampled_u8)
                rms_bins.append(math.sqrt(sq_sum / len(sampled_u8)))
            else:
                step = sampwidth * stride
                total_samples = 0
                sq_sum = 0.0
                for idx in range(0, len(raw) - sampwidth + 1, step):
                    val = int.from_bytes(raw[idx : idx + sampwidth], "little", signed=True)
                    norm = float(val) / float(1 << max(0, (sampwidth - 2) * 8))
                    sq_sum += norm * norm
                    total_samples += 1
                rms_bins.append(math.sqrt(sq_sum / total_samples) if total_samples else 0.0)
    return rms_bins, total_sec


def detect_vocal_energy_chorus_start(
    vocals_wav: Path,
    total_duration_sec: float,
    clip_duration_sec: float,
    *,
    intro_skip_ratio: float = 0.12,
    outro_skip_ratio: float = 0.22,
    outro_min_total_sec: float = 180.0,
) -> float | None:
    """Locate the highest sustained vocal RMS energy window as a DSP chorus fallback."""
    try:
        bins, wav_dur = compute_wav_rms_envelope(vocals_wav, bin_sec=1.0)
    except Exception as exc:
        log(f"DSP vocal RMS envelope unavailable ({type(exc).__name__}: {exc})")
        return None
    if not bins:
        return None
    peak_rms = max(bins)
    if peak_rms <= 10.0:
        return None

    effective_total = total_duration_sec if total_duration_sec > 0 else wav_dur
    win_bins = max(8, min(len(bins), int(round(min(clip_duration_sec, effective_total)))))
    if len(bins) <= win_bins:
        return 0.0

    max_idx = len(bins) - win_bins
    min_idx = min(max_idx, int(round(min(15.0, len(bins) * intro_skip_ratio))))
    if max_idx <= 4:
        min_idx = 0

    # On full-length tracks (>= 3 min), avoid selecting loud wordless choir/ad-lib outros
    # in the final ~22% of the song when a chorus window fits earlier.
    search_max_idx = max_idx
    if outro_skip_ratio > 0.0 and effective_total >= outro_min_total_sec:
        capped_end = int(round(len(bins) * max(0.5, 1.0 - outro_skip_ratio)))
        candidate_max_idx = capped_end - win_bins
        if candidate_max_idx >= min_idx:
            search_max_idx = min(max_idx, candidate_max_idx)

    prefix = [0.0] * (len(bins) + 1)
    for idx, val in enumerate(bins):
        prefix[idx + 1] = prefix[idx] + val

    best_idx = min_idx
    best_score = -1.0
    for start_idx in range(min_idx, search_max_idx + 1):
        score = prefix[start_idx + win_bins] - prefix[start_idx]
        if score > best_score:
            best_score = score
            best_idx = start_idx

    # Trim leading near-silence inside the selected window up to 5 seconds forward.
    win_peak = max(bins[best_idx : best_idx + win_bins])
    onset_thresh = win_peak * 0.35
    chosen_idx = best_idx
    for offset in range(min(5, search_max_idx - best_idx + 1)):
        if bins[best_idx + offset] >= onset_thresh:
            chosen_idx = best_idx + offset
            break

    return _clamp_start(float(chosen_idx), effective_total, clip_duration_sec)


def find_chorus_start_sec(
    segments: list[dict[str, Any]],
    anchor: str,
    fallback_start_sec: float,
    total_duration_sec: float,
    clip_duration_sec: float,
    *,
    vocal_wav: Path | None = None,
) -> tuple[float, str]:
    """Resolve chorus trim start timestamp from ASR segments, DSP vocal RMS, or safe fallback."""
    clean_anchor = normalize_zh_text(anchor)
    if clean_anchor and segments:
        for seg in segments:
            seg_text = normalize_zh_text(str(seg.get("text", "")))
            if clean_anchor in seg_text:
                raw_start = max(0.0, float(seg.get("start", 0.0)) - 0.35)
                return _clamp_start(raw_start, total_duration_sec, clip_duration_sec), (
                    f"matched_anchor:{seg.get('text', '')}"
                )

        if len(clean_anchor) >= 3:
            substrings = [clean_anchor[i : i + 3] for i in range(len(clean_anchor) - 2)]
            for seg in segments:
                seg_text = normalize_zh_text(str(seg.get("text", "")))
                if any(sub in seg_text for sub in substrings):
                    raw_start = max(0.0, float(seg.get("start", 0.0)) - 0.35)
                    return _clamp_start(raw_start, total_duration_sec, clip_duration_sec), (
                        f"fuzzy_anchor:{seg.get('text', '')}"
                    )

    if vocal_wav is not None and vocal_wav.is_file():
        dsp_start = detect_vocal_energy_chorus_start(
            vocal_wav,
            total_duration_sec,
            clip_duration_sec,
        )
        if dsp_start is not None:
            return dsp_start, "dsp_vocal_rms"

    return _clamp_start(fallback_start_sec, total_duration_sec, clip_duration_sec), "fallback"


def _clamp_start(start_sec: float, total_duration_sec: float, clip_duration_sec: float) -> float:
    if total_duration_sec <= 0:
        return max(0.0, float(start_sec))
    max_start = max(0.0, total_duration_sec - min(clip_duration_sec, total_duration_sec))
    return round(min(max(0.0, float(start_sec)), max_start), 2)


def _probe_duration_sec(path: Path) -> float:
    proc = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture=True,
    )
    return float(proc.stdout.strip())


def _detect_volume_stats(path: Path) -> tuple[float, float]:
    """Return `(mean_volume_db, max_volume_db)` via ffmpeg `volumedetect`."""
    proc = _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-i",
            str(path),
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        check=False,
        capture=True,
    )
    text = (proc.stderr or "") + "\n" + (proc.stdout or "")
    mean_match = re.search(r"mean_volume:\s*([-+]?\d+(?:\.\d+)?)\s*dB", text)
    max_match = re.search(r"max_volume:\s*([-+]?\d+(?:\.\d+)?)\s*dB", text)
    mean_db = float(mean_match.group(1)) if mean_match else -18.0
    max_db = float(max_match.group(1)) if max_match else -1.0
    return mean_db, max_db


def _detect_mean_volume_db(path: Path) -> float:
    mean_db, _ = _detect_volume_stats(path)
    return mean_db


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return -60.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(sorted_values) - 1)
    lo = int(math.floor(rank))
    hi = min(len(sorted_values) - 1, int(math.ceil(rank)))
    if lo == hi:
        return sorted_values[lo]
    frac = rank - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def compute_acoustic_metrics(
    vocal_wav: Path,
    mix_mp3: Path,
    chorus_mp3: Path,
    work_dir: Path,
) -> dict[str, Any]:
    """Compute lightweight loudness, weak-section dynamics, and clipping metrics."""
    vocal_mean_db, vocal_max_db = _detect_volume_stats(vocal_wav)
    mix_mean_db, mix_max_db = _detect_volume_stats(mix_mp3)
    chorus_mean_db, chorus_max_db = _detect_volume_stats(chorus_mp3)

    p10_db = chorus_mean_db
    p90_db = chorus_mean_db
    dynamic_range_db = 0.0
    weak_ratio = 0.0

    work_dir.mkdir(parents=True, exist_ok=True)
    probe_wav = work_dir / "chorus_probe.wav"
    try:
        dec = _run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(chorus_mp3),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(probe_wav),
            ],
            check=False,
            capture=True,
        )
        if dec.returncode == 0 and probe_wav.is_file() and probe_wav.stat().st_size > 44:
            bins, _ = compute_wav_rms_envelope(probe_wav, bin_sec=0.5)
            dbs = [20.0 * math.log10(val / 32768.0) for val in bins if val > 0.0]
            active_dbs = [d for d in dbs if d > -45.0]
            if active_dbs:
                sorted_dbs = sorted(active_dbs)
                p10_db = _percentile(sorted_dbs, 10.0)
                p90_db = _percentile(sorted_dbs, 90.0)
                dynamic_range_db = max(0.0, p90_db - p10_db)
                weak_thresh = p90_db - 8.0
                weak_ratio = sum(1 for d in active_dbs if d < weak_thresh) / float(len(active_dbs))
    except Exception as exc:
        log(f"Warning: chorus RMS dynamics probe skipped ({type(exc).__name__}: {exc})")
    finally:
        probe_wav.unlink(missing_ok=True)

    return {
        "vocal_mean_db": round(vocal_mean_db, 2),
        "vocal_max_db": round(vocal_max_db, 2),
        "mix_mean_db": round(mix_mean_db, 2),
        "mix_max_db": round(mix_max_db, 2),
        "chorus_mean_db": round(chorus_mean_db, 2),
        "chorus_max_db": round(chorus_max_db, 2),
        "chorus_p10_rms_db": round(p10_db, 2),
        "chorus_p90_rms_db": round(p90_db, 2),
        "chorus_dynamic_range_db": round(dynamic_range_db, 2),
        "chorus_weak_ratio": round(weak_ratio, 3),
        "clipped_peak_flag": bool(chorus_max_db >= -0.1 or mix_max_db >= -0.1),
    }


def _sanitize_cache_token(value: str, fallback: str = "unknown") -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "", value.strip().lower())
    return cleaned[:32] or fallback


def compute_weight_cache_key(mode: str = "cover") -> str:
    """Deterministic version key for high-frequency SVC / RVC + audio-separator weights."""
    raw_mode = str(mode or "").strip().lower()
    if raw_mode == "svc":
        spec = {
            "schema": WEIGHT_CACHE_SCHEMA_VERSION,
            "mode": "svc",
            "primary_sep": list(PRIMARY_SEP_MODELS),
            "karaoke_sep": list(KARAOKE_SEP_MODELS),
            "svc_models": list(SVC_WEIGHT_MODELS),
        }
        digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode("utf-8")).hexdigest()
        return f"svc_weights_{digest[:12]}"
    norm_mode = "cover" if raw_mode == "cover" else "all"
    spec = {
        "schema": WEIGHT_CACHE_SCHEMA_VERSION,
        "mode": norm_mode,
        "primary_sep": list(PRIMARY_SEP_MODELS),
        "karaoke_sep": list(KARAOKE_SEP_MODELS),
        "dereverb": list(DEREVERB_MODELS),
        "applio_f0": "rmvpe",
        "applio_embedder": "contentvec",
    }
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode("utf-8")).hexdigest()
    return f"weights_{norm_mode}_{digest[:12]}"


def _detect_os_id() -> str:
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        vals: dict[str, str] = {}
        for line in os_release.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
        distro = vals.get("ID", "")
        ver = vals.get("VERSION_ID", "")
        if distro:
            return _sanitize_cache_token(f"{distro}{ver}")
    return _sanitize_cache_token(platform.system(), "unknown")


def _detect_cuda_version(nvidia_smi_output: str = "") -> str:
    if nvidia_smi_output:
        match = re.search(r"CUDA Version:\s*([0-9]+\.[0-9]+)", nvidia_smi_output)
        if match:
            return _sanitize_cache_token(match.group(1))
    cuda_json = Path("/usr/local/cuda/version.json")
    if cuda_json.is_file():
        try:
            data = json.loads(cuda_json.read_text(encoding="utf-8"))
            ver = str((data.get("cuda") or {}).get("version") or "")
            if ver:
                parts = ver.split(".")
                return _sanitize_cache_token(".".join(parts[:2]))
        except Exception:
            pass
    try:
        proc = subprocess.run(
            ["nvidia-smi"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            match = re.search(r"CUDA Version:\s*([0-9]+\.[0-9]+)", proc.stdout or "")
            if match:
                return _sanitize_cache_token(match.group(1))
    except Exception:
        pass
    return "unknown"


def _detect_gpu_compute_cap() -> tuple[int, int] | None:
    """Query primary CUDA GPU compute capability `(major, minor)` via `nvidia-smi`."""
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            first_line = proc.stdout.strip().splitlines()[0].strip()
            match = re.match(r"^(\d+)\.(\d+)$", first_line)
            if match:
                return int(match.group(1)), int(match.group(2))
    except Exception:
        pass
    return None


def _is_blackwell_gpu(compute_cap: tuple[int, int] | None) -> bool:
    return compute_cap is not None and compute_cap[0] >= 10


def _collect_cuda12_lib_dirs(*venvs: Path) -> list[str]:
    """Collect CUDA 12 / cuDNN shared-library dirs across venvs for ctranslate2/faster-whisper."""
    found: list[str] = []
    seen: set[str] = set()
    for venv in venvs:
        lib_root = venv / "lib"
        if not lib_root.is_dir():
            continue
        for nvidia_dir in sorted(lib_root.glob("python*/site-packages/nvidia/*/lib")):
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


def compute_runtime_fingerprint(
    *,
    python_version: str = "",
    cuda_version: str = "",
    os_id: str = "",
    arch: str = "",
    nvidia_smi_output: str = "",
) -> str:
    """Compute base-image fingerprint (`os_arch_pyX.Y_cudaA.B`) gating venv cache reuse."""
    py = _sanitize_cache_token(
        python_version or f"{sys.version_info.major}.{sys.version_info.minor}"
    )
    os_tok = _sanitize_cache_token(os_id or _detect_os_id())
    arch_tok = _sanitize_cache_token(arch or platform.machine())
    cuda_tok = _sanitize_cache_token(cuda_version or _detect_cuda_version(nvidia_smi_output))
    return f"{os_tok}_{arch_tok}_py{py}_cuda{cuda_tok}"


def compute_venv_cache_key(fingerprint: str, *, req_hash: str = "") -> str:
    """Deterministic version key for Python virtualenv cache bound to runtime fingerprint."""
    safe_fp = re.sub(r"[^a-z0-9._-]+", "_", fingerprint.strip().lower()).strip("_") or "unknown"
    spec = {
        "schema": VENV_CACHE_SCHEMA_VERSION,
        "fingerprint": safe_fp,
        "req_hash": req_hash.strip().lower(),
    }
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode("utf-8")).hexdigest()
    return f"venv_{safe_fp[:48]}_{digest[:10]}"


def _requirements_fingerprint(applio_dir: Path) -> str:
    req_file = applio_dir / "requirements-engine.txt"
    if not req_file.is_file():
        return ""
    return sha256_file(req_file)[:16]


def _has_applio_pretrained_weights(applio_dir: Path, mode: str = "cover") -> bool:
    """Check whether essential RMVPE + ContentVec (and HiFi-GAN for train) weights exist."""
    search_roots = [applio_dir / "rvc" / "models", applio_dir / "assets"]
    found_names: list[str] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        for p in root.rglob("*"):
            if p.is_file() and p.stat().st_size > 0:
                found_names.append(p.as_posix().lower())
    has_rmvpe = any(
        "rmvpe" in name and name.endswith((".pt", ".pth", ".onnx")) for name in found_names
    )
    has_contentvec = any(
        "contentvec" in name and name.endswith((".bin", ".pt", ".pth", ".safetensors"))
        for name in found_names
    )
    if not (has_rmvpe and has_contentvec):
        return False
    if str(mode or "").strip().lower() != "cover":
        has_hifigan = any("pretrained" in name and name.endswith(".pth") for name in found_names)
        if not has_hifigan:
            return False
    return True


def _has_svc_cached_weights(
    sep_models_dir: Path = DEFAULT_SEP_MODELS_DIR,
    svc_hf_cache: Path = DEFAULT_SVC_HF_CACHE,
) -> bool:
    """Return True when separation weights or SVC HuggingFace weights exist to cache."""
    if sep_models_dir.is_dir():
        for p in sep_models_dir.rglob("*"):
            if (
                p.is_file()
                and not p.is_symlink()
                and not p.name.startswith(".")
                and p.suffix.lower() in _WEIGHT_CACHE_EXTS
                and p.stat().st_size > 0
            ):
                return True
    if svc_hf_cache.is_dir():
        for p in svc_hf_cache.rglob("*"):
            if (
                p.is_file()
                and not p.is_symlink()
                and ".locks" not in p.parts
                and not p.name.endswith((".lock", ".tmp", ".incomplete"))
                and p.stat().st_size > 0
            ):
                return True
    return False


def _is_safe_archive_symlink(
    parts: tuple[str, ...],
    linkname: str,
    stage_root: Path,
    *,
    allow_abs_venv_python: bool = False,
) -> bool:
    """Validate that an archive symlink stays inside its root (or exact bin/python for venv)."""
    if not linkname or "\x00" in linkname or "\\" in linkname:
        return False
    if os.path.isabs(linkname):
        if not allow_abs_venv_python or len(parts) != 3 or parts[1] != "bin":
            return False
        if ".." in linkname.split("/") or linkname.endswith("/"):
            return False
        return bool(_ALLOWED_VENV_ABS_PYTHON_RE.fullmatch(os.path.normpath(linkname)))
    top_root = (stage_root / parts[0]).resolve()
    link_parent = stage_root.joinpath(*parts[:-1])
    return Path(os.path.normpath(str(link_parent / linkname))).is_relative_to(top_root)


def _compress_tar_to_zst(raw_tar: Path, output_path: Path) -> str:
    """Compress raw tar into `.tar.zst` via `zstd` CLI (or gzip fallback if zstd absent)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_suffix(output_path.suffix + ".tmp")
    zstd_bin = shutil.which("zstd")
    try:
        if zstd_bin:
            proc = subprocess.run(
                [zstd_bin, "-T0", "-1", "-q", "-f", str(raw_tar), "-o", str(tmp_out)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
                tmp_out.replace(output_path)
                return "zstd"
            tmp_out.unlink(missing_ok=True)
        # Fallback to gzip compression only for small archives (host/test envs without zstd);
        # single-threaded Python gzip on multi-GB weights stalls for >10 minutes on Colab.
        raw_size = raw_tar.stat().st_size if raw_tar.is_file() else 0
        if raw_size > _GZIP_FALLBACK_MAX_BYTES:
            raise RuntimeError(
                f"zstd binary required for large archive ({raw_size} B > "
                f"{_GZIP_FALLBACK_MAX_BYTES} B)"
            )
        import gzip

        with raw_tar.open("rb") as src, gzip.open(tmp_out, "wb", compresslevel=3) as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        tmp_out.replace(output_path)
        return "gzip"
    finally:
        tmp_out.unlink(missing_ok=True)


def _decompress_zst_if_needed(archive_path: Path, work_dir: Path) -> tuple[Path, bool]:
    """If `archive_path` starts with zstd magic bytes, decompress to a temp tar file."""
    with archive_path.open("rb") as handle:
        magic = handle.read(4)
    if magic != _ZSTD_MAGIC:
        return archive_path, False
    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        raise RuntimeError("zstd binary required to extract .tar.zst weight cache")
    out_tar = work_dir / f"decompressed_{uuid.uuid4().hex[:8]}.tar"
    proc = subprocess.run(
        [zstd_bin, "-d", "-q", "-f", str(archive_path), "-o", str(out_tar)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not out_tar.is_file():
        out_tar.unlink(missing_ok=True)
        raise ValueError("weight_cache_zstd_decompress_failed")
    return out_tar, True


def _collect_weight_entries(root_dir: Path, prefix: str) -> list[tuple[Path, str]]:
    """Collect non-hidden, non-symlink weight files under `root_dir` under archive `prefix`."""
    if not root_dir.is_dir():
        return []
    return [
        (p, f"{prefix}/{p.relative_to(root_dir).as_posix()}")
        for p in sorted(root_dir.rglob("*"))
        if (
            p.is_file()
            and not p.is_symlink()
            and not p.name.startswith(".")
            and p.suffix.lower() in _WEIGHT_CACHE_EXTS
        )
    ]


def _collect_hf_cache_entries(svc_hf_cache: Path) -> list[tuple[Path, str]]:
    """Collect HuggingFace cache files and safe internal relative symlinks."""
    if not svc_hf_cache.is_dir():
        return []
    hf_root = svc_hf_cache.resolve()
    entries: list[tuple[Path, str]] = []
    for p in sorted(svc_hf_cache.rglob("*")):
        rel_parts = p.relative_to(svc_hf_cache).parts
        if (
            not rel_parts
            or ".locks" in rel_parts
            or p.name.endswith((".lock", ".tmp", ".incomplete"))
        ):
            continue
        if p.is_symlink():
            raw_target = os.readlink(p)
            if os.path.isabs(raw_target):
                continue
            resolved = Path(os.path.normpath(str(p.parent / raw_target)))
            if not resolved.is_relative_to(hf_root):
                continue
            entries.append((p, f"svc_hf_cache/{p.relative_to(svc_hf_cache).as_posix()}"))
        elif p.is_file():
            entries.append((p, f"svc_hf_cache/{p.relative_to(svc_hf_cache).as_posix()}"))
    return entries


def _pack_tar_entries(
    entries: list[tuple[Path, str]],
    output_path: Path,
    *,
    compress_zst: bool = False,
) -> str | None:
    """Atomically write `(src_path, arcname)` entries to a tar (or zstd/gzip-compressed tar)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_tar = output_path.parent / f".tmp_pack_{uuid.uuid4().hex[:8]}.tar"
    try:
        with tarfile.open(tmp_tar, "w") as tf:
            for src_path, arcname in entries:
                tf.add(src_path, arcname=arcname, recursive=False)
        if compress_zst:
            return _compress_tar_to_zst(tmp_tar, output_path)
        tmp_tar.replace(output_path)
        return None
    finally:
        tmp_tar.unlink(missing_ok=True)


def _verify_archive_sha256(
    archive_path: Path,
    expected_sha256: str,
    *,
    required: bool,
    missing_label: str,
    mismatch_error: str,
) -> str:
    if not archive_path.is_file():
        raise FileNotFoundError(f"{missing_label} missing: {archive_path}")
    actual_sha = sha256_file(archive_path)
    clean_exp = expected_sha256.strip()
    if required or clean_exp:
        if not _SHA256_RE.fullmatch(clean_exp) or actual_sha.lower() != clean_exp.lower():
            raise ValueError(mismatch_error)
    return actual_sha


def _normalize_archive_member_parts(
    raw_name: str,
    allowed_top: frozenset[str],
    archive_label: str,
) -> tuple[str, ...]:
    if not raw_name or raw_name.startswith("/") or "\\" in raw_name:
        raise ValueError(f"Disallowed path in {archive_label}: {raw_name}")
    cleaned: list[str] = []
    for part in raw_name.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise ValueError(f"Disallowed path in {archive_label}: {raw_name}")
        cleaned.append(part)
    if not cleaned or cleaned[0] not in allowed_top:
        raise ValueError(f"Disallowed path in {archive_label}: {raw_name}")
    return tuple(cleaned)


def _validate_tar_members(
    members: list[tarfile.TarInfo],
    stage_root: Path,
    *,
    archive_label: str,
    allowed_top: frozenset[str],
    is_safe_symlink: Callable[[tuple[str, ...], str, Path], bool],
    symlink_error_prefix: str,
) -> list[tuple[tarfile.TarInfo, tuple[str, ...]]]:
    """Validate all tar members against traversal, disallowed roots, and unsafe symlinks."""
    validated: list[tuple[tarfile.TarInfo, tuple[str, ...]]] = []
    symlink_paths: set[tuple[str, ...]] = set()
    non_symlink_paths: set[tuple[str, ...]] = set()

    for member in members:
        if member.islnk() or member.isdev() or member.isfifo():
            raise ValueError(f"Unsafe member in {archive_label}: {member.name}")
        if not (member.isdir() or member.isreg() or member.issym()):
            raise ValueError(f"Unsafe member in {archive_label}: {member.name}")
        parts = _normalize_archive_member_parts(member.name, allowed_top, archive_label)
        target = Path(os.path.normpath(str(stage_root.joinpath(*parts))))
        if not target.is_relative_to(stage_root):
            raise ValueError(f"Path traversal in {archive_label}: {member.name}")
        if member.issym():
            if not is_safe_symlink(parts, member.linkname or "", stage_root):
                raise ValueError(f"{symlink_error_prefix} in {archive_label}: {member.name}")
            if parts in non_symlink_paths:
                raise ValueError(f"Symlink collision in {archive_label}: {member.name}")
            symlink_paths.add(parts)
        else:
            if parts in symlink_paths:
                raise ValueError(f"Symlink collision in {archive_label}: {member.name}")
            non_symlink_paths.add(parts)
        validated.append((member, parts))

    for member, parts in validated:
        for depth in range(1, len(parts)):
            if parts[:depth] in symlink_paths:
                raise ValueError(f"Path traverses symlink in {archive_label}: {member.name}")
    return validated


def _extract_validated_tar_members(
    tf: tarfile.TarFile,
    validated: list[tuple[tarfile.TarInfo, tuple[str, ...]]],
    stage_root: Path,
    *,
    archive_label: str,
    target_prefixes: frozenset[str] | None = None,
    preserve_exec_mode: bool = False,
) -> None:
    """Extract validated dirs/files first, then materialize validated symlinks."""
    selected = [
        (member, parts)
        for member, parts in validated
        if target_prefixes is None or parts[0] in target_prefixes
    ]
    for member, parts in selected:
        if member.issym():
            continue
        dest = stage_root.joinpath(*parts)
        if member.isdir():
            dest.mkdir(parents=True, exist_ok=True)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.parent.resolve().is_relative_to(stage_root):
            raise ValueError(f"Path traversal in {archive_label}: {member.name}")
        src_fp = tf.extractfile(member)
        if src_fp is None:
            raise ValueError(f"Unreadable member in {archive_label}: {member.name}")
        with src_fp, dest.open("wb") as out_fp:
            shutil.copyfileobj(src_fp, out_fp, length=1024 * 1024)
        if preserve_exec_mode:
            os.chmod(dest, 0o755 if (member.mode & 0o111) else 0o644)

    for member, parts in selected:
        if not member.issym():
            continue
        dest = stage_root.joinpath(*parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.parent.resolve().is_relative_to(stage_root):
            raise ValueError(f"Path traversal in {archive_label}: {member.name}")
        if os.path.lexists(dest):
            dest.unlink()
        os.symlink(member.linkname, dest)


def pack_svc_weight_cache(
    output_archive: Path,
    *,
    sep_models_dir: Path = DEFAULT_SEP_MODELS_DIR,
    svc_hf_cache: Path = DEFAULT_SVC_HF_CACHE,
    include_svc_hf_cache: bool = True,
) -> dict[str, Any]:
    """Pack BS-RoFormer `sep_models` (and optionally `svc_hf_cache`) into `.tar.zst`."""
    sep_entries = _collect_weight_entries(sep_models_dir, "sep_models")
    svc_entries = _collect_hf_cache_entries(svc_hf_cache) if include_svc_hf_cache else []
    entries = sep_entries + svc_entries
    if not entries:
        raise FileNotFoundError("No SVC or separator weight files found to pack into cache archive")

    compression = _pack_tar_entries(entries, output_archive, compress_zst=True)
    return {
        "path": output_archive,
        "sha256": sha256_file(output_archive),
        "size": output_archive.stat().st_size,
        "file_count": len(entries),
        "sep_model_files": len(sep_entries),
        "svc_model_files": len(svc_entries),
        "compression": compression or "gzip",
    }


def pack_weight_cache(
    output_tar: Path,
    *,
    applio_dir: Path = DEFAULT_APPLIO_DIR,
    sep_models_dir: Path = DEFAULT_SEP_MODELS_DIR,
) -> dict[str, Any]:
    """Pack high-frequency separation + Applio pretrained weights into an uncompressed tar."""
    sep_entries = _collect_weight_entries(sep_models_dir, "sep_models")
    applio_entries = _collect_weight_entries(
        applio_dir / "rvc" / "models", "applio_rvc_models"
    ) + _collect_weight_entries(applio_dir / "assets", "applio_assets")
    entries = sep_entries + applio_entries
    if not entries:
        raise FileNotFoundError("No weight files found to pack into cache archive")

    _pack_tar_entries(entries, output_tar, compress_zst=False)
    return {
        "path": output_tar,
        "sha256": sha256_file(output_tar),
        "size": output_tar.stat().st_size,
        "file_count": len(entries),
        "sep_model_files": len(sep_entries),
        "applio_model_files": len(applio_entries),
    }


def _move_staged_weight_prefix(src_sub: Path, dest_base: Path) -> int:
    moved = 0
    for item in sorted(src_sub.rglob("*")):
        if item.is_dir() and not item.is_symlink():
            continue
        dst = dest_base / item.relative_to(src_sub)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if item.is_symlink():
            link_target = os.readlink(item)
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            os.symlink(link_target, dst)
        elif item.is_file():
            shutil.move(str(item), str(dst))
        else:
            continue
        moved += 1
    return moved


def restore_weight_cache(
    tar_path: Path,
    *,
    expected_sha256: str = "",
    applio_dir: Path = DEFAULT_APPLIO_DIR,
    sep_models_dir: Path = DEFAULT_SEP_MODELS_DIR,
    svc_hf_cache: Path = DEFAULT_SVC_HF_CACHE,
    only_prefixes: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Verify SHA-256 and safely restore cached separation + Applio/SVC weights."""
    actual_sha = _verify_archive_sha256(
        tar_path,
        expected_sha256,
        required=False,
        missing_label="Weight cache archive",
        mismatch_error="weight_cache_sha256_mismatch",
    )
    allowed_roots = {
        "sep_models": sep_models_dir,
        "applio_rvc_models": applio_dir / "rvc" / "models",
        "applio_assets": applio_dir / "assets",
        "svc_hf_cache": svc_hf_cache,
    }
    target_prefixes = (
        frozenset(only_prefixes) if only_prefixes is not None else frozenset(allowed_roots)
    )
    counts = {"sep_models": 0, "applio": 0, "svc_hf_cache": 0}

    with tempfile.TemporaryDirectory(prefix="hakimi_wcache_", dir=tar_path.parent) as stage_str:
        stage_root = Path(stage_str).resolve()
        open_tar_path, created_temp_tar = _decompress_zst_if_needed(tar_path, stage_root)
        try:
            with tarfile.open(open_tar_path, "r:*") as tf:
                validated = _validate_tar_members(
                    tf.getmembers(),
                    stage_root,
                    archive_label="weight cache archive",
                    allowed_top=frozenset(allowed_roots),
                    is_safe_symlink=lambda parts, link, root: (
                        parts[0] == "svc_hf_cache" and _is_safe_archive_symlink(parts, link, root)
                    ),
                    symlink_error_prefix="Unsafe member",
                )
                _extract_validated_tar_members(
                    tf,
                    validated,
                    stage_root,
                    archive_label="weight cache archive",
                    target_prefixes=target_prefixes,
                    preserve_exec_mode=False,
                )
        finally:
            if created_temp_tar:
                open_tar_path.unlink(missing_ok=True)

        for prefix, dest_base in allowed_roots.items():
            if prefix not in target_prefixes:
                continue
            src_sub = stage_root / prefix
            if not src_sub.is_dir():
                continue
            moved = _move_staged_weight_prefix(src_sub, dest_base)
            bucket = prefix if prefix in counts else "applio"
            counts[bucket] += moved

    restored = sum(counts.values())
    if restored == 0:
        raise ValueError("weight_cache_empty")
    return {
        "file_count": restored,
        "sep_model_files": counts["sep_models"],
        "applio_model_files": counts["applio"],
        "svc_model_files": counts["svc_hf_cache"],
        "sha256": actual_sha,
    }


def pack_venv_cache(
    output_tar: Path,
    *,
    rvc_venv: Path = DEFAULT_RVC_VENV,
    sep_venv: Path = DEFAULT_SEP_VENV,
    fingerprint: str,
) -> dict[str, Any]:
    """Pack `rvc-venv` and `sep-venv` into a gzipped tarball bound to runtime fingerprint."""
    if not fingerprint or "unknown" in fingerprint:
        raise ValueError("venv_fingerprint_unknown")
    if not (rvc_venv / "bin" / "python").exists() or not (sep_venv / "bin" / "python").exists():
        raise FileNotFoundError("Virtualenvs incomplete for cache packaging")
    output_tar.parent.mkdir(parents=True, exist_ok=True)
    tmp_tar = output_tar.with_suffix(output_tar.suffix + ".tmp")
    try:
        with tarfile.open(tmp_tar, "w:gz", compresslevel=1) as tf:
            tf.add(rvc_venv, arcname="rvc-venv", recursive=True)
            tf.add(sep_venv, arcname="sep-venv", recursive=True)
        tmp_tar.replace(output_tar)
    finally:
        tmp_tar.unlink(missing_ok=True)
    return {
        "path": output_tar,
        "sha256": sha256_file(output_tar),
        "size": output_tar.stat().st_size,
        "fingerprint": fingerprint,
    }


def restore_venv_cache(
    tar_path: Path,
    *,
    expected_sha256: str,
    expected_fingerprint: str,
    actual_fingerprint: str,
    rvc_venv: Path = DEFAULT_RVC_VENV,
    sep_venv: Path = DEFAULT_SEP_VENV,
) -> dict[str, Any]:
    """Restore cached virtualenvs ONLY when base image fingerprint & SHA-256 match exactly."""
    if (
        not actual_fingerprint
        or not expected_fingerprint
        or "unknown" in actual_fingerprint
        or actual_fingerprint != expected_fingerprint
    ):
        raise ValueError("venv_fingerprint_mismatch")
    actual_sha = _verify_archive_sha256(
        tar_path,
        expected_sha256,
        required=True,
        missing_label="Venv cache archive",
        mismatch_error="venv_cache_sha256_mismatch",
    )

    with tempfile.TemporaryDirectory(prefix="hakimi_vcache_", dir=tar_path.parent) as stage_str:
        stage_root = Path(stage_str).resolve()
        with tarfile.open(tar_path, "r:*") as tf:
            validated = _validate_tar_members(
                tf.getmembers(),
                stage_root,
                archive_label="venv cache archive",
                allowed_top=frozenset({"rvc-venv", "sep-venv"}),
                is_safe_symlink=lambda parts, link, root: _is_safe_archive_symlink(
                    parts, link, root, allow_abs_venv_python=True
                ),
                symlink_error_prefix="Unsafe symlink",
            )
            _extract_validated_tar_members(
                tf,
                validated,
                stage_root,
                archive_label="venv cache archive",
                preserve_exec_mode=True,
            )

        staged_rvc = stage_root / "rvc-venv"
        staged_sep = stage_root / "sep-venv"
        if not os.path.lexists(staged_rvc / "bin" / "python") or not os.path.lexists(
            staged_sep / "bin" / "python"
        ):
            raise ValueError("venv_cache_incomplete")

        for staged, dst in ((staged_rvc, rvc_venv), (staged_sep, sep_venv)):
            if dst.exists():
                shutil.rmtree(dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staged), str(dst))

    return {"fingerprint": actual_fingerprint, "sha256": actual_sha}


def _resolve_drive_cache_entry(
    *,
    drive_token: str,
    cache_folder_id: str,
    cache_key: str,
    expected_kind: str,
    explicit_file_id: str = "",
    explicit_sha256: str = "",
    expected_fingerprint: str = "",
    actual_fingerprint: str = "",
) -> tuple[str, str, str, str | None]:
    """Resolve `(archive_id, expected_sha, expected_fp, fail_reason)` from explicit ID or Drive."""
    archive_id = explicit_file_id.strip()
    expected_sha = explicit_sha256.strip().lower()
    expected_fp = expected_fingerprint.strip()
    if archive_id:
        if expected_kind == "venv" and expected_fp != actual_fingerprint:
            log(
                f"Venv cache fingerprint mismatch: expected={expected_fp}, "
                f"actual={actual_fingerprint}; falling back to clean install."
            )
            return "", "", "", "fingerprint_mismatch"
    else:
        if not cache_folder_id:
            return "", "", "", "cache_folder_unconfigured"
        entry = _drive_find_file_in_folder(
            drive_token, cache_folder_id, f"{cache_key}.manifest.json"
        )
        if entry is None:
            return "", "", "", "cache_miss"
        manifest = _drive_download_json(drive_token, entry["id"])
        if str(manifest.get("version_key") or "") != cache_key:
            return "", "", "", "version_mismatch"
        if str(manifest.get("kind") or "") != expected_kind:
            return "", "", "", "kind_mismatch"
        if expected_kind == "venv":
            expected_fp = str(manifest.get("fingerprint") or "").strip()
            if expected_fp != actual_fingerprint:
                return "", "", "", "fingerprint_mismatch"
        archive_id = str(manifest.get("archive_file_id") or "").strip()
        expected_sha = str(manifest.get("sha256") or "").strip().lower()
    if not archive_id or not _SHA256_RE.fullmatch(expected_sha):
        return "", "", "", "manifest_invalid"
    return archive_id, expected_sha, expected_fp, None


def _restore_drive_cache(
    kind: str,
    *,
    drive_token: str,
    cache_folder_id: str,
    cache_key: str,
    work_dir: Path,
    explicit_file_id: str = "",
    explicit_sha256: str = "",
    explicit_fingerprint: str = "",
    actual_fingerprint: str = "",
    applio_dir: Path = DEFAULT_APPLIO_DIR,
    sep_models_dir: Path = DEFAULT_SEP_MODELS_DIR,
    svc_hf_cache: Path = DEFAULT_SVC_HF_CACHE,
    only_prefixes: tuple[str, ...] | None = None,
    rvc_venv: Path = DEFAULT_RVC_VENV,
    sep_venv: Path = DEFAULT_SEP_VENV,
) -> tuple[bool, str | None, dict[str, Any]]:
    """Unified Drive cache restore for `kind in {"weights", "venv"}`."""
    if kind == "venv" and (not actual_fingerprint or "unknown" in actual_fingerprint):
        return False, "fingerprint_unknown", {}
    label = "Venv" if kind == "venv" else "Weight"
    suffix = (
        ".tar.gz"
        if kind == "venv"
        else (".tar.zst" if cache_key.startswith("svc_weights_") else ".tar")
    )
    try:
        archive_id, expected_sha, expected_fp, fail_reason = _resolve_drive_cache_entry(
            drive_token=drive_token,
            cache_folder_id=cache_folder_id,
            cache_key=cache_key,
            expected_kind=kind,
            explicit_file_id=explicit_file_id,
            explicit_sha256=explicit_sha256,
            expected_fingerprint=explicit_fingerprint,
            actual_fingerprint=actual_fingerprint,
        )
        if fail_reason is not None:
            return False, fail_reason, {}

        cache_tmp = work_dir / "_cache_dl"
        cache_tmp.mkdir(parents=True, exist_ok=True)
        tar_path = cache_tmp / f"{cache_key}{suffix}"
        try:
            _drive_download_to_path(drive_token, archive_id, tar_path)
            if kind == "venv":
                info = restore_venv_cache(
                    tar_path,
                    expected_sha256=expected_sha,
                    expected_fingerprint=expected_fp,
                    actual_fingerprint=actual_fingerprint,
                    rvc_venv=rvc_venv,
                    sep_venv=sep_venv,
                )
                log(f"Venv cache HIT ({cache_key}, fp={actual_fingerprint}).")
            else:
                info = restore_weight_cache(
                    tar_path,
                    expected_sha256=expected_sha,
                    applio_dir=applio_dir,
                    sep_models_dir=sep_models_dir,
                    svc_hf_cache=svc_hf_cache,
                    only_prefixes=only_prefixes,
                )
                log(
                    f"Weight cache HIT ({cache_key}): restored {info['file_count']} file(s) "
                    f"(sep={info['sep_model_files']}, applio={info['applio_model_files']}, "
                    f"svc={info.get('svc_model_files', 0)})."
                )
            return True, None, info
        finally:
            tar_path.unlink(missing_ok=True)
    except Exception as exc:
        reason = scrub_secrets(f"{type(exc).__name__}:{exc}")[:120]
        log(f"{label} cache fallback ({cache_key}): {reason}")
        return False, reason, {}


def _writeback_drive_cache(
    cache_type: str,
    *,
    drive_token: str,
    cache_folder_id: str,
    cache_key: str,
    work_dir: Path,
    applio_dir: Path = DEFAULT_APPLIO_DIR,
    sep_models_dir: Path = DEFAULT_SEP_MODELS_DIR,
    svc_hf_cache: Path = DEFAULT_SVC_HF_CACHE,
    rvc_venv: Path = DEFAULT_RVC_VENV,
    sep_venv: Path = DEFAULT_SEP_VENV,
    fingerprint: str = "",
    include_svc_hf_cache: bool = True,
) -> bool:
    """Atomically write cache archive first, then commit `.manifest.json` to Drive."""
    if not drive_token or not cache_folder_id:
        return False
    if cache_type == "venv" and (not fingerprint or "unknown" in fingerprint):
        return False

    specs: dict[str, tuple[str, str, str, str]] = {
        "svc_weights": ("SVC weight", "weights", WEIGHT_CACHE_SCHEMA_VERSION, ".tar.zst"),
        "rvc_weights": ("Weight", "weights", WEIGHT_CACHE_SCHEMA_VERSION, ".tar"),
        "venv": ("Venv", "venv", VENV_CACHE_SCHEMA_VERSION, ".tar.gz"),
    }
    if cache_type not in specs:
        raise ValueError(f"Unsupported cache_type: {cache_type!r}")
    label, cache_kind, schema_version, temp_ext = specs[cache_type]

    cache_tmp = work_dir / "_cache_wb"
    cache_tmp.mkdir(parents=True, exist_ok=True)
    archive_path = cache_tmp / f"{cache_key}{temp_ext}"
    try:
        if cache_type == "svc_weights":
            packed = pack_svc_weight_cache(
                archive_path,
                sep_models_dir=sep_models_dir,
                svc_hf_cache=svc_hf_cache,
                include_svc_hf_cache=include_svc_hf_cache,
            )
            archive_name = f"{cache_key}.tar.zst"
            mime_type = (
                "application/zstd" if packed["compression"] == "zstd" else "application/gzip"
            )
            extra_manifest = {
                "file_count": packed["file_count"],
                "sep_model_files": packed["sep_model_files"],
                "svc_model_files": packed["svc_model_files"],
                "compression": packed["compression"],
            }
            detail = (
                f"{packed['size']} B, sep={packed['sep_model_files']}, "
                f"svc={packed['svc_model_files']}, codec={packed['compression']}"
            )
        elif cache_type == "rvc_weights":
            packed = pack_weight_cache(
                archive_path, applio_dir=applio_dir, sep_models_dir=sep_models_dir
            )
            archive_name = f"{cache_key}_{packed['sha256'][:8]}.tar"
            mime_type = "application/x-tar"
            extra_manifest = {
                "file_count": packed["file_count"],
                "sep_model_files": packed["sep_model_files"],
                "applio_model_files": packed["applio_model_files"],
            }
            detail = f"{packed['size']} B, files={packed['file_count']}"
        else:
            packed = pack_venv_cache(
                archive_path, rvc_venv=rvc_venv, sep_venv=sep_venv, fingerprint=fingerprint
            )
            archive_name = f"{cache_key}_{packed['sha256'][:8]}.tar.gz"
            mime_type = "application/gzip"
            extra_manifest = {"fingerprint": fingerprint}
            detail = f"{packed['size']} B"

        up = _drive_upload_from_path(
            drive_token,
            cache_folder_id,
            archive_path,
            archive_name,
            mime_type,
            replace_existing=True,
            app_properties={
                "hakimi_songs_role": "cache",
                "cache_kind": cache_kind,
                "cache_key": cache_key[:100],
            },
        )
        manifest = {
            "schema": schema_version,
            "kind": cache_kind,
            "version_key": cache_key,
            "archive_file_id": up["file_id"],
            "archive_name": up["name"],
            "sha256": packed["sha256"],
            "size": packed["size"],
            "created_at": int(time.time()),
            **extra_manifest,
        }
        _drive_upload_json(
            drive_token,
            cache_folder_id,
            f"{cache_key}.manifest.json",
            manifest,
            replace_existing=True,
            app_properties={"hakimi_songs_role": "cache", "cache_key": cache_key[:100]},
        )
        log(f"{label} cache atomic writeback committed: {cache_key} ({detail})")
        return True
    except Exception as exc:
        log(f"Warning: {label.lower()} cache writeback skipped ({type(exc).__name__}: {exc})")
        return False
    finally:
        archive_path.unlink(missing_ok=True)


def _effective_marker(marker: Path, default_path: Path) -> Path:
    if marker != default_path:
        return marker
    if SETUP_MARKER != Path("/content/.hakimi_setup_done"):
        return SETUP_MARKER.parent / default_path.name
    return marker


def _setup_sep_venv(uv_bin: str, sep_venv: Path) -> None:
    if not (sep_venv / "bin" / "python").is_file():
        log(f"Creating {sep_venv} (Python 3.12)...")
        _run([uv_bin, "venv", "--python", "3.12", str(sep_venv)])
    sep_py = str(sep_venv / "bin" / "python")
    log("Installing audio-separator[gpu] into sep-venv...")
    _run(
        [
            uv_bin,
            "pip",
            "install",
            "--python",
            sep_py,
            "audio-separator[gpu]",
            "audioread",
            "librosa<1.0",
            "soundfile",
            "numpy",
        ]
    )
    _run(
        [
            sep_py,
            "-c",
            "from audio_separator.separator import Separator; print('sep_import_ok')",
        ]
    )
    log("Installing optional faster-whisper into sep-venv for lyric anchor detection...")
    fw_proc = _run(
        [uv_bin, "pip", "install", "--python", sep_py, "faster-whisper"],
        check=False,
    )
    if fw_proc.returncode != 0:
        log("Warning: faster-whisper install failed; cover will use fallback chorus timestamp.")

    log("Restoring onnxruntime-gpu in sep-venv after faster-whisper install...")
    _run([uv_bin, "pip", "uninstall", "--python", sep_py, "onnxruntime"], check=False)
    _run(
        [uv_bin, "pip", "install", "--python", sep_py, "--reinstall", "onnxruntime-gpu"],
        check=False,
    )


def _setup_svc_runtime(
    uv_bin: str,
    *,
    svc_venv: Path,
    seed_vc_dir: Path,
    yingmusic_dir: Path,
    svc_hf_cache: Path,
) -> None:
    _ensure_svc_system_deps()
    if not (svc_venv / "bin" / "python").is_file():
        log(f"Creating isolated {svc_venv} (Python 3.12) for 44.1 kHz SVC...")
        _run([uv_bin, "venv", "--python", "3.12", str(svc_venv)])
    svc_py = str(svc_venv / "bin" / "python")
    compute_cap = _detect_gpu_compute_cap()
    if _is_blackwell_gpu(compute_cap):
        assert compute_cap is not None
        log(
            f"Detected Blackwell GPU (sm_{compute_cap[0]}{compute_cap[1]}); "
            "installing CUDA 12.8 PyTorch 2.8.0 into svc-venv..."
        )
        _run(
            [
                uv_bin,
                "pip",
                "install",
                "--python",
                svc_py,
                "--index-url",
                SVC_BLACKWELL_TORCH_INDEX_URL,
                *SVC_BLACKWELL_TORCH_PACKAGES,
            ]
        )
        non_torch_pkgs = [
            pkg for pkg in SVC_PIP_PACKAGES if not pkg.startswith(("torch==", "torchaudio=="))
        ]
        log("Installing Seed-VC / YingMusic-SVC non-torch dependencies into svc-venv...")
        _run([uv_bin, "pip", "install", "--python", svc_py, *non_torch_pkgs])
    else:
        log("Installing tested Seed-VC / YingMusic-SVC dependencies into svc-venv...")
        _run([uv_bin, "pip", "install", "--python", svc_py, *SVC_PIP_PACKAGES])
    _run(
        [
            svc_py,
            "-c",
            (
                "import torch, torchaudio, transformers, dac; "
                "assert torch.cuda.is_available(); "
                "assert float((torch.zeros(4, device='cuda') + 1).sum().item()) == 4.0; "
                "print('svc_import_ok', torch.__version__, transformers.__version__)"
            ),
        ]
    )
    if not (seed_vc_dir / "inference.py").is_file():
        log(f"Cloning Plachtaa/seed-vc into {seed_vc_dir}...")
        _run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "https://github.com/Plachtaa/seed-vc.git",
                str(seed_vc_dir),
            ]
        )
    if not (yingmusic_dir / "my_inference.py").is_file():
        log(f"Cloning GiantAILab/YingMusic-SVC into {yingmusic_dir}...")
        _run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "https://github.com/GiantAILab/YingMusic-SVC.git",
                str(yingmusic_dir),
            ]
        )
    _link_shared_hf_cache(seed_vc_dir, svc_hf_cache)
    _link_shared_hf_cache(yingmusic_dir, svc_hf_cache)


def action_setup(
    *,
    applio_dir: Path = DEFAULT_APPLIO_DIR,
    rvc_venv: Path = DEFAULT_RVC_VENV,
    sep_venv: Path = DEFAULT_SEP_VENV,
    svc_venv: Path = DEFAULT_SVC_VENV,
    seed_vc_dir: Path = DEFAULT_SEED_VC_DIR,
    yingmusic_dir: Path = DEFAULT_YINGMUSIC_DIR,
    svc_hf_cache: Path = DEFAULT_SVC_HF_CACHE,
    sep_models_dir: Path = DEFAULT_SEP_MODELS_DIR,
    force: bool = False,
    mode: str = "all",
    drive_token: str = "",
    cache_folder_id: str = "",
    cache_weights_file_id: str = "",
    cache_weights_sha256: str = "",
    cache_venv_enabled: bool = False,
    cache_venv_file_id: str = "",
    cache_venv_sha256: str = "",
    cache_venv_fingerprint: str = "",
    cache_writeback: bool = False,
) -> dict[str, Any]:
    """Provision GPU check, ffmpeg, uv, sep-venv, and requested SVC or Applio/RVC runtime."""
    norm_mode = str(mode or "all").strip().lower() or "all"
    is_svc_only = norm_mode == "svc"
    cache_key_mode = "svc" if is_svc_only else ("cover" if norm_mode in {"cover", "rvc"} else "all")
    weight_cache_key = compute_weight_cache_key(cache_key_mode)
    sep_marker = _effective_marker(SEP_SETUP_MARKER, Path("/content/.hakimi_sep_setup_done"))
    svc_marker = _effective_marker(SVC_SETUP_MARKER, Path("/content/.hakimi_svc_setup_done"))

    cache_status: dict[str, Any] = {
        "setup_mode": norm_mode,
        "setup_skipped_warm": False,
        "weight_cache_key": weight_cache_key,
        "weight_cache_hit": None,
        "weight_cache_written": False,
        "weight_cache_has_sep_models": False,
        "weight_cache_has_svc_models": False,
        "weight_fallback_reason": None,
        "venv_cache_hit": None,
        "venv_cache_written": False,
        "venv_fallback_reason": None,
        "runtime_fingerprint": "",
    }
    if is_svc_only:
        if (
            not force
            and sep_marker.is_file()
            and svc_marker.is_file()
            and sep_venv.exists()
            and svc_venv.exists()
        ):
            log("SVC + separator setup markers already present; skipping reinstall.")
            cache_status["setup_skipped_warm"] = True
            return cache_status
    elif SETUP_MARKER.is_file() and not force and rvc_venv.exists() and sep_venv.exists():
        log("Setup marker already present; skipping environment reinstall.")
        cache_status["setup_skipped_warm"] = True
        return cache_status

    gpu_proc = _run(["nvidia-smi"], check=False, capture=True)
    if gpu_proc.returncode != 0:
        raise RuntimeError(
            "CUDA GPU not available on this Colab runtime (`nvidia-smi` failed). "
            "Please allocate a GPU runtime (T4/L4)."
        )
    log((gpu_proc.stdout or "").splitlines()[0] if gpu_proc.stdout else "GPU verified.")

    actual_fp = compute_runtime_fingerprint(nvidia_smi_output=gpu_proc.stdout or "")
    cache_status["runtime_fingerprint"] = actual_fp

    _ensure_ffmpeg()
    uv_bin = _ensure_uv()

    if is_svc_only:
        if drive_token and (cache_folder_id or cache_weights_file_id):
            weight_hit, weight_reason, weight_info = _restore_drive_cache(
                "weights",
                drive_token=drive_token,
                cache_folder_id=cache_folder_id,
                cache_key=weight_cache_key,
                applio_dir=applio_dir,
                sep_models_dir=sep_models_dir,
                svc_hf_cache=svc_hf_cache,
                work_dir=DEFAULT_WORK_DIR,
                explicit_file_id=cache_weights_file_id,
                explicit_sha256=cache_weights_sha256,
                only_prefixes=("sep_models", "svc_hf_cache"),
            )
            cache_status["weight_cache_hit"] = weight_hit
            cache_status["weight_fallback_reason"] = weight_reason
            cache_status["weight_cache_has_sep_models"] = bool(weight_info.get("sep_model_files"))
            cache_status["weight_cache_has_svc_models"] = bool(weight_info.get("svc_model_files"))

        if force or not (sep_marker.is_file() and (sep_venv / "bin" / "python").is_file()):
            _setup_sep_venv(uv_bin, sep_venv)
            sep_marker.parent.mkdir(parents=True, exist_ok=True)
            sep_marker.write_text("ok\n", encoding="utf-8")
        else:
            log("Reusing warm sep-venv already installed on this Colab VM.")

        if force or not (svc_marker.is_file() and (svc_venv / "bin" / "python").is_file()):
            _setup_svc_runtime(
                uv_bin,
                svc_venv=svc_venv,
                seed_vc_dir=seed_vc_dir,
                yingmusic_dir=yingmusic_dir,
                svc_hf_cache=svc_hf_cache,
            )
            svc_marker.parent.mkdir(parents=True, exist_ok=True)
            svc_marker.write_text("ok\n", encoding="utf-8")
        else:
            _link_shared_hf_cache(seed_vc_dir, svc_hf_cache)
            _link_shared_hf_cache(yingmusic_dir, svc_hf_cache)
            log("Reusing warm svc-venv already installed on this Colab VM.")

        log("Colab GPU SVC environment setup complete (Applio/RVC skipped).")
        return cache_status

    if not (applio_dir / "core.py").is_file():
        log(f"Cloning Applio into {applio_dir}...")
        _run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "https://github.com/IAHispano/Applio.git",
                str(applio_dir),
            ]
        )

    venv_cache_key = compute_venv_cache_key(
        actual_fp, req_hash=_requirements_fingerprint(applio_dir)
    )
    venv_hit = False
    if cache_venv_enabled and drive_token and (cache_folder_id or cache_venv_file_id):
        venv_hit, venv_reason, _ = _restore_drive_cache(
            "venv",
            drive_token=drive_token,
            cache_folder_id=cache_folder_id,
            cache_key=venv_cache_key,
            actual_fingerprint=actual_fp,
            rvc_venv=rvc_venv,
            sep_venv=sep_venv,
            work_dir=DEFAULT_WORK_DIR,
            explicit_file_id=cache_venv_file_id,
            explicit_sha256=cache_venv_sha256,
            explicit_fingerprint=cache_venv_fingerprint,
        )
        cache_status["venv_cache_hit"] = venv_hit
        cache_status["venv_fallback_reason"] = venv_reason

    weight_hit = False
    weight_info: dict[str, Any] = {}
    if drive_token and (cache_folder_id or cache_weights_file_id):
        weight_hit, weight_reason, weight_info = _restore_drive_cache(
            "weights",
            drive_token=drive_token,
            cache_folder_id=cache_folder_id,
            cache_key=weight_cache_key,
            applio_dir=applio_dir,
            sep_models_dir=sep_models_dir,
            work_dir=DEFAULT_WORK_DIR,
            explicit_file_id=cache_weights_file_id,
            explicit_sha256=cache_weights_sha256,
        )
        cache_status["weight_cache_hit"] = weight_hit
        cache_status["weight_fallback_reason"] = weight_reason
        cache_status["weight_cache_has_sep_models"] = bool(weight_info.get("sep_model_files"))

    if not venv_hit:
        if not (rvc_venv / "bin" / "python").is_file():
            log(f"Creating {rvc_venv} (Python 3.12)...")
            _run([uv_bin, "venv", "--python", "3.12", str(rvc_venv)])
        rvc_py = str(rvc_venv / "bin" / "python")
        req_file = applio_dir / "requirements-engine.txt"
        log("Installing Applio engine dependencies into rvc-venv...")
        _run([uv_bin, "pip", "install", "--python", rvc_py, "-r", str(req_file), "scikit-learn"])
    else:
        rvc_py = str(rvc_venv / "bin" / "python")

    if weight_hit and _has_applio_pretrained_weights(applio_dir, mode=cache_key_mode):
        log("Applio pretrained weights restored from Drive cache; skipping prerequisites download.")
    else:
        pretrain_flag = (
            "--no-pretraineds-hifigan" if cache_key_mode == "cover" else "--pretraineds-hifigan"
        )
        log("Downloading Applio pretrained weights & RMVPE/ContentVec...")
        _run(
            [
                rvc_py,
                str(applio_dir / "core.py"),
                "prerequisites",
                pretrain_flag,
                "--models",
                "--no-exe",
            ],
            cwd=applio_dir,
            env={"APPLIO_ROOT": str(applio_dir), "APPLIO_LOGS_DIR": str(applio_dir / "logs")},
        )

    if not venv_hit and (
        force or not (sep_marker.is_file() and (sep_venv / "bin" / "python").is_file())
    ):
        _setup_sep_venv(uv_bin, sep_venv)
    else:
        sep_py = str(sep_venv / "bin" / "python")
        _run(
            [
                sep_py,
                "-c",
                "from audio_separator.separator import Separator; print('sep_import_ok')",
            ]
        )

    sep_marker.parent.mkdir(parents=True, exist_ok=True)
    sep_marker.write_text("ok\n", encoding="utf-8")
    SETUP_MARKER.parent.mkdir(parents=True, exist_ok=True)
    SETUP_MARKER.write_text("ok\n", encoding="utf-8")

    if cache_writeback and drive_token and cache_folder_id:
        if cache_venv_enabled and not venv_hit:
            cache_status["venv_cache_written"] = _writeback_drive_cache(
                "venv",
                drive_token=drive_token,
                cache_folder_id=cache_folder_id,
                cache_key=venv_cache_key,
                fingerprint=actual_fp,
                rvc_venv=rvc_venv,
                sep_venv=sep_venv,
                work_dir=DEFAULT_WORK_DIR,
            )
        if not weight_hit and _has_applio_pretrained_weights(applio_dir, mode=cache_key_mode):
            cache_status["weight_cache_written"] = _writeback_drive_cache(
                "rvc_weights",
                drive_token=drive_token,
                cache_folder_id=cache_folder_id,
                cache_key=weight_cache_key,
                applio_dir=applio_dir,
                sep_models_dir=sep_models_dir,
                work_dir=DEFAULT_WORK_DIR,
            )

    log("Colab GPU environment setup complete.")
    return cache_status


def _normalize_mono_wav(src_path: Path, dst_path: Path, sample_rate: int) -> None:
    """Transcode an audio clip into mono PCM16 WAV at the target training sample rate."""
    _run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(src_path),
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dst_path),
        ]
    )


def action_train(
    *,
    model_name: str = "hakimi",
    dataset_tar: Path = DEFAULT_WORK_DIR / "dataset.tar.gz",
    epochs: int = 150,
    save_every: int = 30,
    batch_size: int = 12,
    sample_rate: int = 48000,
    chunk_mb: int = 6,
    applio_dir: Path = DEFAULT_APPLIO_DIR,
    rvc_venv: Path = DEFAULT_RVC_VENV,
    sep_venv: Path = DEFAULT_SEP_VENV,
    out_dir: Path = DEFAULT_OUT_DIR,
    chunks_dir: Path = DEFAULT_CHUNKS_DIR,
) -> tuple[Path, Path]:
    """Run dataset preparation/separation -> Applio preprocess -> extract -> train -> export."""
    if not dataset_tar.is_file():
        raise FileNotFoundError(f"Dataset archive not found: {dataset_tar}")

    raw_dir = DEFAULT_WORK_DIR / "dataset_raw"
    if raw_dir.exists():
        shutil.rmtree(raw_dir)
    _safe_extract_tar(dataset_tar, raw_dir)

    dataset_dir = DEFAULT_WORK_DIR / "dataset"
    if dataset_dir.exists():
        shutil.rmtree(dataset_dir)
    dataset_dir.mkdir(parents=True, exist_ok=True)

    train_sep_dir = DEFAULT_WORK_DIR / "train_sep"
    if train_sep_dir.exists():
        shutil.rmtree(train_sep_dir)

    songs_root = raw_dir / "songs"
    song_inputs: list[Path] = []
    dry_inputs: list[Path] = []
    for path in sorted(raw_dir.rglob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.suffix.lower() not in SUPPORTED_AUDIO_EXTS:
            continue
        if path.is_relative_to(songs_root):
            song_inputs.append(path)
        else:
            dry_inputs.append(path)

    sep_py = str(sep_venv / "bin" / "python")
    for idx, song_src in enumerate(song_inputs, start=1):
        log(f"Separating vocals from training song {idx}/{len(song_inputs)}: {song_src.name}...")
        dry_stem, _, _ = _separate_clean_lead_vocals(
            sep_py, song_src, train_sep_dir / f"song_{idx:04d}", label=song_src.name
        )
        _normalize_mono_wav(dry_stem, dataset_dir / f"song_{idx:04d}.wav", sample_rate)

    for idx, dry_src in enumerate(dry_inputs, start=1):
        _normalize_mono_wav(dry_src, dataset_dir / f"clip_{idx:04d}.wav", sample_rate)

    prepared_wavs = sorted(p for p in dataset_dir.glob("*.wav") if p.is_file())
    if len(prepared_wavs) < 1:
        raise ValueError(
            f"Expected >= 1 prepared .wav files in dataset, found {len(prepared_wavs)}"
        )
    log(
        f"Prepared {len(prepared_wavs)} training WAV files "
        f"({len(dry_inputs)} dry, {len(song_inputs)} songs) in {dataset_dir}"
    )

    rvc_py = str(rvc_venv / "bin" / "python")
    logs_dir = applio_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    cpu_cores = str(max(1, min(os.cpu_count() or 2, 8)))
    applio_env = {
        "APPLIO_ROOT": str(applio_dir),
        "APPLIO_LOGS_DIR": str(logs_dir),
    }

    log(f"Step 1/3: Applio preprocess ({model_name}, {sample_rate}Hz)...")
    prep_proc = _run(
        [
            rvc_py,
            str(applio_dir / "core.py"),
            "preprocess",
            "--model-name",
            model_name,
            "--dataset-path",
            str(dataset_dir),
            "--sample-rate",
            str(sample_rate),
            "--cpu-cores",
            cpu_cores,
            "--cut-preprocess",
            "Automatic",
            "--chunk-len",
            "3.0",
            "--overlap-len",
            "0.3",
            "--normalization-mode",
            "post",
        ],
        cwd=applio_dir,
        env=applio_env,
    )
    exp_dir = logs_dir / model_name
    sliced_wavs = list((exp_dir / "sliced_audios").glob("*.wav"))
    if "preprocessing failed" in prep_proc.stdout.lower() or not sliced_wavs:
        raise RuntimeError(
            f"Applio preprocess produced {len(sliced_wavs)} sliced clips.\n"
            f"Tail:\n{prep_proc.stdout[-1500:]}"
        )
    log(f"Preprocess produced {len(sliced_wavs)} sliced WAV clips.")

    log("Step 2/3: Applio extract (RMVPE + ContentVec)...")
    ext_proc = _run(
        [
            rvc_py,
            str(applio_dir / "core.py"),
            "extract",
            "--model-name",
            model_name,
            "--f0-method",
            "rmvpe",
            "--cpu-cores",
            cpu_cores,
            "--gpu",
            "0",
            "--sample-rate",
            str(sample_rate),
            "--embedder-model",
            "contentvec",
            "--include-mutes",
            "2",
        ],
        cwd=applio_dir,
        env=applio_env,
    )
    extracted_npys = list((exp_dir / "extracted").glob("*.npy"))
    if (
        "extraction failed" in ext_proc.stdout.lower()
        or not (exp_dir / "filelist.txt").is_file()
        or not extracted_npys
    ):
        raise RuntimeError(
            f"Applio extract failed (npy={len(extracted_npys)}, "
            f"filelist={(exp_dir / 'filelist.txt').is_file()}).\n"
            f"Tail:\n{ext_proc.stdout[-1500:]}"
        )
    log(f"Extract produced {len(extracted_npys)} feature vectors + filelist.txt.")

    log(f"Step 3/3: Applio train (epochs={epochs}, batch_size={batch_size})...")
    train_proc = _run(
        [
            rvc_py,
            str(applio_dir / "core.py"),
            "train",
            "--model-name",
            model_name,
            "--vocoder",
            "HiFi-GAN",
            "--save-every-epoch",
            str(save_every),
            "--save-only-latest",
            "--save-every-weights",
            "--total-epoch",
            str(epochs),
            "--sample-rate",
            str(sample_rate),
            "--batch-size",
            str(batch_size),
            "--gpu",
            "0",
            "--pretrained",
            "--cache-data-in-gpu",
            "--index-algorithm",
            "Auto",
        ],
        cwd=applio_dir,
        env=applio_env,
    )
    if "training failed" in train_proc.stdout.lower():
        raise RuntimeError(f"Applio train failed.\nTail:\n{train_proc.stdout[-1500:]}")

    pth_src, idx_src = find_trained_artifacts(logs_dir, model_name, target_epochs=epochs)
    if idx_src is None:
        log("Index file not emitted automatically; running explicit `core.py index`...")
        _run(
            [
                rvc_py,
                str(applio_dir / "core.py"),
                "index",
                "--model-name",
                model_name,
                "--index-algorithm",
                "Auto",
            ],
            cwd=applio_dir,
            env=applio_env,
        )
        pth_src, idx_src = find_trained_artifacts(logs_dir, model_name, target_epochs=epochs)
    if idx_src is None:
        raise FileNotFoundError(f"Failed to locate .index file for {model_name}")

    out_dir.mkdir(parents=True, exist_ok=True)
    final_pth = out_dir / f"{model_name}.pth"
    final_idx = out_dir / f"{model_name}.index"
    shutil.copy2(pth_src, final_pth)
    shutil.copy2(idx_src, final_idx)
    log(f"Saved trained model: {final_pth} ({final_pth.stat().st_size} B)")
    log(f"Saved trained index: {final_idx} ({final_idx.stat().st_size} B)")

    split_file(final_pth, chunks_dir / f"{model_name}_pth", chunk_mb=chunk_mb)
    split_file(final_idx, chunks_dir / f"{model_name}_index", chunk_mb=chunk_mb)
    return final_pth, final_idx


def _separate_with_sep_venv(
    sep_py: str,
    input_wav: Path,
    sep_out_dir: Path,
    model_names: tuple[str, ...],
    *,
    is_dereverb: bool = False,
) -> tuple[Path, Path | None]:
    sep_out_dir.mkdir(parents=True, exist_ok=True)
    helper = DEFAULT_WORK_DIR / "_run_audio_sep.py"
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.write_text(
        """import json, sys
from pathlib import Path
from audio_separator.separator import Separator

audio_path, out_dir, models_json, model_dir = sys.argv[1:5]
models = json.loads(models_json)
last_err = None
for m in models:
    try:
        sep = Separator(output_dir=out_dir, output_format="WAV", model_file_dir=model_dir)
        sep.load_model(model_filename=m)
        files = sep.separate(audio_path)
        resolved = [str(Path(out_dir, f)) if not Path(f).is_absolute() else f for f in files]
        print("__SEP_FILES__=" + json.dumps(resolved))
        print("__SEP_MODEL__=" + m)
        sys.exit(0)
    except Exception as exc:
        last_err = exc
        print(f"[sep] Model {m} failed: {exc}", file=sys.stderr)
raise RuntimeError(f"All separation models failed: {last_err}")
""",
        encoding="utf-8",
    )
    proc = _run(
        [
            sep_py,
            str(helper),
            str(input_wav),
            str(sep_out_dir),
            json.dumps(list(model_names)),
            str(DEFAULT_SEP_MODELS_DIR),
        ],
        capture=True,
        check=False,
    )
    if proc.stdout:
        print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr, flush=True)
    if proc.returncode != 0:
        raise RuntimeError(f"audio-separator failed with exit {proc.returncode}")

    files: list[Path] = []
    for line in proc.stdout.splitlines():
        if line.startswith("__SEP_FILES__="):
            files = [Path(p) for p in json.loads(line.split("=", 1)[1])]
            break
    if not files:
        files = sorted(sep_out_dir.glob("*.wav"))
    if not files:
        raise FileNotFoundError(f"No separated stems written in {sep_out_dir}")

    if is_dereverb:
        dry = next(
            (
                p
                for p in files
                if any(
                    k in p.name.lower()
                    for k in ("no reverb", "no echo", "noreverb", "noecho", "dry")
                )
            ),
            files[0],
        )
        return dry, None

    inst = next(
        (
            p
            for p in files
            if any(k in p.name.lower() for k in ("instrumental", "no vocal", "no_vocal", "backing"))
        ),
        None,
    )
    vocals = next(
        (p for p in files if "vocal" in p.name.lower() and p != inst),
        None,
    )
    if vocals is None or inst is None:
        if len(files) >= 2:
            if vocals is None:
                vocals = files[0] if inst != files[0] else files[1]
            if inst is None:
                inst = files[1] if vocals != files[1] else files[0]
        else:
            raise FileNotFoundError(f"Could not resolve vocals/instrumental stems from {files}")
    return vocals, inst


def _separate_clean_lead_vocals(
    sep_py: str,
    input_audio: Path,
    work_dir: Path,
    *,
    label: str = "cover",
    skip_backing: bool = False,
    skip_dereverb: bool = False,
) -> tuple[Path, Path, Path | None]:
    """Run primary separation -> optional karaoke -> optional best-effort dereverb.

    Returns ``(lead_vocals_wav, instrumental_wav, backing_vocals_wav)``.
    """
    vocals_wav, inst_wav = _separate_with_sep_venv(
        sep_py, input_audio, work_dir / "stems", PRIMARY_SEP_MODELS
    )
    assert inst_wav is not None

    lead_vocals_wav = vocals_wav
    backing_vocals_wav: Path | None = None
    if skip_backing:
        log(
            f"Skipping karaoke lead/backing separation ({label}: skip_backing=True); "
            "preserving full lead vocals."
        )
    else:
        try:
            log(f"Running best-effort karaoke lead/backing vocal separation ({label})...")
            lead_vocals_wav, backing_vocals_wav = _separate_with_sep_venv(
                sep_py, vocals_wav, work_dir / "karaoke", KARAOKE_SEP_MODELS
            )
        except Exception as exc:
            log(f"Warning: karaoke separation skipped ({label}: {exc}); keeping full vocals stem.")
            lead_vocals_wav = vocals_wav
            backing_vocals_wav = None

    if skip_dereverb:
        log(
            f"Skipping de-echo/de-reverb pass ({label}: skip_dereverb=True); "
            "preserving full breathy/reverb lead vocal body."
        )
        return lead_vocals_wav, inst_wav, backing_vocals_wav

    dry_vocals_wav = lead_vocals_wav
    try:
        log(f"Running best-effort de-echo/de-reverb pass on lead vocals ({label})...")
        dry_vocals_wav, _ = _separate_with_sep_venv(
            sep_py,
            lead_vocals_wav,
            work_dir / "dereverb",
            DEREVERB_MODELS,
            is_dereverb=True,
        )
    except Exception as exc:
        log(f"De-reverb skipped ({label}: {exc}); proceeding with lead vocals stem.")
        dry_vocals_wav = lead_vocals_wav

    return dry_vocals_wav, inst_wav, backing_vocals_wav


def _require_bool_arg(name: str, value: Any) -> None:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")


def _clamp_backing_gain_db(value: float) -> float:
    """Validate finite non-bool numeric backing_gain_db and clamp to [-24.0, -6.0] dB."""
    if isinstance(value, bool):
        raise ValueError("backing_gain_db must be numeric, not bool")
    try:
        val = float(value)
    except (TypeError, ValueError):
        raise ValueError("backing_gain_db must be a finite float") from None
    if not math.isfinite(val):
        raise ValueError("backing_gain_db must be finite")
    return max(MIN_BACKING_GAIN_DB, min(MAX_BACKING_GAIN_DB, val))


def _validate_cover_engine(engine: str) -> str:
    norm = str(engine or "").strip().lower()
    if norm not in VALID_COVER_ENGINES:
        raise ValueError(f"Unsupported cover engine: {engine!r}")
    return norm


def _validate_svc_steps(steps: int | None) -> int:
    if steps is None:
        return DEFAULT_SVC_STEPS
    if isinstance(steps, bool) or not isinstance(steps, int):
        raise ValueError("svc_steps must be an integer, not bool")
    if not (MIN_SVC_STEPS <= steps <= MAX_SVC_STEPS):
        raise ValueError(f"svc_steps must be between {MIN_SVC_STEPS} and {MAX_SVC_STEPS}")
    return steps


def _validate_vocal_profile(vocal_profile: str) -> str:
    norm = str(vocal_profile or "").strip().lower()
    if norm not in {"svc", "rvc"}:
        raise ValueError(f"Unsupported vocal_profile: {vocal_profile!r}")
    return norm


def build_mix_filter_complex(
    gain_db: float,
    *,
    has_backing: bool = False,
    backing_gain_db: float = DEFAULT_BACKING_GAIN_DB,
    skip_backing: bool = True,
    vocal_profile: str = "svc",
) -> str:
    """Build ffmpeg filter_complex graph with weak-section dynamic lift and profile EQ."""
    if isinstance(gain_db, bool):
        raise ValueError("gain_db must be numeric, not bool")
    try:
        clean_gain = float(gain_db)
    except (TypeError, ValueError):
        raise ValueError("gain_db must be a finite float") from None
    if not math.isfinite(clean_gain):
        raise ValueError("gain_db must be finite")
    if not isinstance(skip_backing, bool):
        raise ValueError("skip_backing must be a boolean")
    clamped_db = _clamp_backing_gain_db(backing_gain_db)
    profile = _validate_vocal_profile(vocal_profile)

    if profile == "rvc":
        eq_chain = "equalizer=f=3100:t=q:w=1.5:g=-1.2,equalizer=f=6800:t=q:w=2.0:g=-2.0,"
        amb_send = (
            "[vwet]highpass=f=300,lowpass=f=3800,"
            "aecho=0.8:0.6:23|41|67:0.18|0.12|0.08,volume=0.12[vamb];"
        )
    else:
        eq_chain = "equalizer=f=3200:t=q:w=1.4:g=1.2,equalizer=f=6800:t=q:w=2.0:g=-1.5,"
        amb_send = (
            "[vwet]highpass=f=300,lowpass=f=4000,"
            "aecho=0.8:0.6:23|41|67:0.16|0.10|0.06,volume=0.12[vamb];"
        )

    weak_lift = (
        "compand=attacks=0.05:decays=0.35:soft-knee=6:"
        "points=-80/-80|-48/-48|-36/-31.5|-24/-19|-14/-12.5|-6/-6|0/-1,"
        "acompressor=threshold=-20dB:ratio=2.2:attack=12:release=170:makeup=1.5dB,"
    )
    vocal_bus = (
        f"[0:a]volume={clean_gain:.2f}dB,highpass=f=85,"
        + eq_chain
        + weak_lift
        + "aformat=channel_layouts=stereo,asplit=2[vdry][vwet];"
        + amb_send
        + "[vdry][vamb]amix=inputs=2:duration=longest:normalize=0[v];"
    )
    inst_bus = "[1:a]volume=-0.8dB[inst];"
    if has_backing and not skip_backing:
        return (
            vocal_bus
            + inst_bus
            + f"[2:a]highpass=f=220,lowpass=f=3200,volume={clamped_db:.1f}dB[bg];"
            + "[v][inst][bg]amix=inputs=3:duration=longest:normalize=0,"
            + "alimiter=level_in=1:level_out=0.92:limit=0.92:attack=5:release=60[m]"
        )
    return (
        vocal_bus
        + inst_bus
        + "[v][inst]amix=inputs=2:duration=longest:normalize=0,"
        + "alimiter=level_in=1:level_out=0.92:limit=0.92:attack=5:release=60[m]"
    )


def _transcribe_for_chorus(sep_py: str, dry_vocals_wav: Path) -> list[dict[str, Any]]:
    script = """import json, subprocess, sys
import numpy as np
from faster_whisper import WhisperModel

def _load_audio_16k(path):
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            path,
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        err_tail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[-240:]
        raise RuntimeError(f"ffmpeg 16k decode failed (rc={proc.returncode}): {err_tail}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()

audio = _load_audio_16k(sys.argv[1])
if audio.size == 0:
    print("[whisper] empty audio after 16k decode.", file=sys.stderr)
    print("__WHISPER_SEGS__=[]")
    sys.exit(0)

def _run_model(device, compute_type):
    model = WhisperModel("small", device=device, compute_type=compute_type)
    try:
        segments, info = model.transcribe(audio, vad_filter=True)
        return list(segments), info
    except Exception as vad_exc:
        print(
            f"[whisper] vad_filter=True failed on {device} "
            f"({type(vad_exc).__name__}: {vad_exc}); retrying without VAD.",
            file=sys.stderr,
        )
        segments, info = model.transcribe(audio, vad_filter=False)
        return list(segments), info

seg_list = None
info = None
used_device = "cuda"
try:
    seg_list, info = _run_model("cuda", "float16")
except Exception as cuda_exc:
    print(
        f"[whisper] CUDA transcribe failed ({type(cuda_exc).__name__}: {cuda_exc}); "
        "falling back to CPU int8.",
        file=sys.stderr,
    )
    used_device = "cpu"
    seg_list, info = _run_model("cpu", "int8")

out = [{"start": float(s.start), "end": float(s.end), "text": s.text} for s in seg_list]
detected_lang = getattr(info, "language", "unknown") or "unknown"
print(
    f"[whisper] transcribed {len(out)} segment(s) on {used_device} (lang={detected_lang}).",
    file=sys.stderr,
)
print("__WHISPER_SEGS__=" + json.dumps(out, ensure_ascii=False))
"""
    candidate_venvs: list[Path] = []
    try:
        py_path = Path(sep_py)
        if py_path.is_absolute() or len(py_path.parts) > 1:
            candidate_venvs.append(py_path.resolve().parent.parent)
    except Exception:
        pass
    for default_venv in (DEFAULT_SVC_VENV, DEFAULT_RVC_VENV, DEFAULT_SEP_VENV):
        if default_venv not in candidate_venvs:
            candidate_venvs.append(default_venv)
    cuda12_dirs = _collect_cuda12_lib_dirs(*candidate_venvs)
    extra_env: dict[str, str] | None = None
    if cuda12_dirs:
        prev_ld = os.environ.get("LD_LIBRARY_PATH", "").strip()
        joined = ":".join(cuda12_dirs + ([prev_ld] if prev_ld else []))
        extra_env = {"LD_LIBRARY_PATH": joined}

    proc = _run(
        [sep_py, "-c", script, str(dry_vocals_wav)],
        env=extra_env,
        check=False,
        capture=True,
    )
    if proc.stderr:
        for line in proc.stderr.strip().splitlines():
            log(f"whisper stderr: {line}")
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        log(
            f"faster-whisper skipped/failed (exit={proc.returncode}); "
            f"proceeding to DSP vocal RMS / fallback. detail={tail}"
        )
        return []
    for line in proc.stdout.splitlines():
        if line.startswith("__WHISPER_SEGS__="):
            return json.loads(line.split("=", 1)[1])
    log("faster-whisper produced no __WHISPER_SEGS__ marker; proceeding to DSP / fallback.")
    return []


def _normalize_ref_voice(ref_audio: Path, dst_wav: Path) -> Path:
    """Normalize zero-shot reference audio to mono 44.1 kHz PCM16 WAV capped at 24s."""
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            "ffmpeg",
            "-y",
            "-t",
            "24",
            "-i",
            str(ref_audio),
            "-ar",
            "44100",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dst_wav),
        ]
    )
    if not dst_wav.is_file():
        raise FileNotFoundError(f"Normalized reference voice missing: {dst_wav}")
    return dst_wav


def _run_rvc_inference(
    rvc_py: str,
    *,
    applio_dir: Path,
    vocals_wav: Path,
    converted_wav: Path,
    pth_path: Path,
    index_path: Path,
    pitch: int,
    index_rate: float,
    volume_envelope: float,
    protect: float,
) -> Path:
    log(
        f"Running Applio RVC inference (pitch={pitch}, index_rate={index_rate}, "
        f"volume_envelope={volume_envelope})..."
    )
    _run(
        [
            rvc_py,
            str(applio_dir / "core.py"),
            "infer",
            "--input-path",
            str(vocals_wav),
            "--output-path",
            str(converted_wav),
            "--pth-path",
            str(pth_path),
            "--index-path",
            str(index_path),
            "--pitch",
            str(pitch),
            "--index-rate",
            str(index_rate),
            "--volume-envelope",
            str(volume_envelope),
            "--protect",
            str(protect),
            "--f0-method",
            "rmvpe",
            "--embedder-model",
            "contentvec",
            "--export-format",
            "WAV",
        ],
        cwd=applio_dir,
        env={"APPLIO_ROOT": str(applio_dir), "APPLIO_LOGS_DIR": str(applio_dir / "logs")},
    )
    if not converted_wav.is_file():
        raise FileNotFoundError(f"RVC inference output missing: {converted_wav}")
    return converted_wav


def _run_seed_vc_inference(
    svc_py: str,
    *,
    seed_vc_dir: Path,
    hf_cache_dir: Path,
    vocals_wav: Path,
    ref_wav: Path,
    work_dir: Path,
    steps: int,
    cfg: float,
    pitch: int,
) -> Path:
    sub_out = work_dir / "seed_vc_raw"
    if sub_out.exists():
        shutil.rmtree(sub_out)
    sub_out.mkdir(parents=True, exist_ok=True)
    _link_shared_hf_cache(seed_vc_dir, hf_cache_dir)
    log(f"Running Seed-VC 44.1kHz F0 inference (steps={steps}, cfg={cfg}, pitch={pitch})...")
    _run(
        [
            svc_py,
            str(seed_vc_dir / "inference.py"),
            "--source",
            str(vocals_wav),
            "--target",
            str(ref_wav),
            "--output",
            str(sub_out),
            "--diffusion-steps",
            str(steps),
            "--inference-cfg-rate",
            str(cfg),
            "--f0-condition",
            "True",
            "--auto-f0-adjust",
            "False",
            "--semi-tone-shift",
            str(int(pitch)),
            "--fp16",
            "True",
        ],
        cwd=seed_vc_dir,
        env={
            "USE_TF": "0",
            "USE_TORCH": "1",
            "USE_JAX": "0",
            "TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD": "1",
            "HF_HUB_CACHE": str(hf_cache_dir),
        },
    )
    wavs = sorted(sub_out.rglob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not wavs:
        raise FileNotFoundError("Seed-VC inference produced no WAV output")
    return wavs[0]


def _run_yingmusic_svc_inference(
    svc_py: str,
    *,
    yingmusic_dir: Path,
    hf_cache_dir: Path,
    vocals_wav: Path,
    ref_wav: Path,
    work_dir: Path,
    steps: int,
    cfg: float,
) -> Path:
    """Run YingMusic-SVC 44.1kHz inference with semi_tone_shift strictly hard-locked to 0."""
    sub_out = work_dir / "yingmusic_raw"
    if sub_out.exists():
        shutil.rmtree(sub_out)
    sub_out.mkdir(parents=True, exist_ok=True)
    _link_shared_hf_cache(yingmusic_dir, hf_cache_dir)

    runner = sub_out / "_run_yingmusic.py"
    runner.write_text(
        "import os, sys, types\n"
        "import torch\n"
        "from huggingface_hub import hf_hub_download\n"
        "os.environ['HF_HUB_CACHE'] = sys.argv[6]\n"
        "sys.path.insert(0, os.getcwd())\n"
        "import my_inference as mi\n"
        "ckpt_path = hf_hub_download(\n"
        "    repo_id='GiantAILab/YingMusic-SVC',\n"
        "    filename='YingMusic-SVC-full.pt',\n"
        "    cache_dir=sys.argv[6],\n"
        ")\n"
        "args = types.SimpleNamespace(\n"
        "    source=sys.argv[1],\n"
        "    target=sys.argv[2],\n"
        "    diffusion_steps=int(sys.argv[4]),\n"
        "    length_adjust=1.0,\n"
        "    inference_cfg_rate=float(sys.argv[5]),\n"
        "    f0_condition=True,\n"
        "    semi_tone_shift=0,\n"
        "    checkpoint=ckpt_path,\n"
        "    config='./configs/YingMusic-SVC.yml',\n"
        "    expname='hakimi_run',\n"
        "    output=sys.argv[3],\n"
        "    cuda=torch.device('cuda:0' if torch.cuda.is_available() else 'cpu'),\n"
        "    fp16=True,\n"
        "    accompany=None,\n"
        ")\n"
        "bundle = mi.load_models_api(args, device=args.cuda)\n"
        "out_wav = mi.run_inference(args, bundle, device=args.cuda)\n"
        "print('__YING_OUT__=' + str(out_wav), flush=True)\n",
        encoding="utf-8",
    )
    log(
        f"Running YingMusic-SVC 44.1kHz inference "
        f"(steps={steps}, cfg={cfg}, semi_tone_shift=0 locked)..."
    )
    _run(
        [
            svc_py,
            str(runner),
            str(vocals_wav),
            str(ref_wav),
            str(sub_out),
            str(steps),
            str(cfg),
            str(hf_cache_dir),
        ],
        cwd=yingmusic_dir,
        env={
            "USE_TF": "0",
            "USE_TORCH": "1",
            "USE_JAX": "0",
            "TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD": "1",
            "HF_HUB_CACHE": str(hf_cache_dir),
        },
    )
    wavs = sorted(sub_out.rglob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not wavs:
        raise FileNotFoundError("YingMusic-SVC inference produced no WAV output")
    return wavs[0]


def _mix_and_slice_candidate(
    *,
    engine_key: str,
    converted_wav: Path,
    lead_vocals_wav: Path,
    inst_wav: Path,
    backing_vocals_wav: Path | None,
    effective_backing_gain_db: float,
    skip_backing: bool,
    chosen_start: float,
    clamped_dur: float,
    chunk_mb: int,
    work_cover: Path,
    out_dir: Path,
    chunks_dir: Path,
    orig_db: float | None = None,
    skip_chunk_split: bool = False,
) -> tuple[Path, Path, float, dict[str, Any]]:
    resolved_orig_db = _detect_mean_volume_db(lead_vocals_wav) if orig_db is None else orig_db
    conv_db = _detect_mean_volume_db(converted_wav)
    gain_db = max(-12.0, min(12.0, resolved_orig_db - conv_db))
    log(
        f"[{engine_key}] Loudness match: orig={resolved_orig_db:.1f} dB, "
        f"conv={conv_db:.1f} dB -> gain={gain_db:+.2f} dB"
    )

    full_mp3 = out_dir / f"cover_{engine_key}_full.mp3"
    chorus_mp3 = out_dir / f"cover_{engine_key}_chorus.mp3"
    has_backing = backing_vocals_wav is not None
    use_backing = has_backing and not skip_backing
    vocal_profile = "rvc" if engine_key == "rvc" else "svc"
    filter_complex = build_mix_filter_complex(
        gain_db,
        has_backing=has_backing,
        backing_gain_db=effective_backing_gain_db,
        skip_backing=skip_backing,
        vocal_profile=vocal_profile,
    )
    mix_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(converted_wav),
        "-i",
        str(inst_wav),
    ]
    if use_backing and backing_vocals_wav is not None:
        mix_cmd.extend(["-i", str(backing_vocals_wav)])
    mix_cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[m]",
            "-map_metadata",
            "-1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(full_mp3),
        ]
    )
    _run(mix_cmd)

    fade_out_start = max(0.0, clamped_dur - 1.5)
    _run(
        [
            "ffmpeg",
            "-y",
            "-ss",
            f"{chosen_start:.2f}",
            "-t",
            f"{clamped_dur:.2f}",
            "-i",
            str(full_mp3),
            "-af",
            f"afade=t=in:st=0:d=0.3,afade=t=out:st={fade_out_start:.2f}:d=1.5",
            "-map_metadata",
            "-1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(chorus_mp3),
        ]
    )
    if chorus_mp3.stat().st_size > MAX_CHORUS_BYTES:
        log(
            f"[{engine_key}] Chorus MP3 exceeded 1.75 MB; "
            "re-encoding at 96k mono for SongLibrary headroom..."
        )
        tmp_mono = work_cover / f"cover_{engine_key}_chorus_mono.mp3"
        _run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(chorus_mp3),
                "-map_metadata",
                "-1",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "96k",
                "-ar",
                "44100",
                "-ac",
                "1",
                str(tmp_mono),
            ]
        )
        tmp_mono.replace(chorus_mp3)

    metrics = compute_acoustic_metrics(
        converted_wav, full_mp3, chorus_mp3, work_cover / f"metrics_{engine_key}"
    )
    if not skip_chunk_split:
        split_file(full_mp3, chunks_dir / f"cover_{engine_key}_full", chunk_mb=chunk_mb)
        split_file(chorus_mp3, chunks_dir / f"cover_{engine_key}_chorus", chunk_mb=chunk_mb)
    return full_mp3, chorus_mp3, gain_db, metrics


def action_cover(
    *,
    source_audio: Path,
    pth_path: Path | None = None,
    index_path: Path | None = None,
    ref_audio: Path | None = None,
    engine: str | None = None,
    svc_steps: int | None = None,
    svc_cfg: float = DEFAULT_SVC_CFG,
    pitch: int = 0,
    index_rate: float = 0.15,
    protect: float = 0.42,
    volume_envelope: float = DEFAULT_VOLUME_ENVELOPE,
    backing_gain_db: float = DEFAULT_BACKING_GAIN_DB,
    skip_backing: bool = True,
    skip_dereverb: bool = DEFAULT_SKIP_DEREVERB,
    start_sec: str = "auto",
    duration_sec: float = 50.0,
    chorus_anchor: str = "",
    fallback_start_sec: float = 60.0,
    chunk_mb: int = 6,
    skip_chunk_split: bool = False,
    applio_dir: Path = DEFAULT_APPLIO_DIR,
    rvc_venv: Path = DEFAULT_RVC_VENV,
    sep_venv: Path = DEFAULT_SEP_VENV,
    svc_venv: Path = DEFAULT_SVC_VENV,
    seed_vc_dir: Path = DEFAULT_SEED_VC_DIR,
    yingmusic_dir: Path = DEFAULT_YINGMUSIC_DIR,
    svc_hf_cache: Path = DEFAULT_SVC_HF_CACHE,
    out_dir: Path = DEFAULT_OUT_DIR,
    chunks_dir: Path = DEFAULT_CHUNKS_DIR,
    time_budget_sec: float | None = None,
) -> dict[str, Any]:
    """Run shared BS-RoFormer separation, SVC/RVC engine(s), weak-lift mix, and aligned chorus."""
    cover_started_monotonic = time.monotonic()
    effective_time_budget: float | None = None
    if time_budget_sec is not None:
        if isinstance(time_budget_sec, bool) or not math.isfinite(float(time_budget_sec)):
            raise ValueError("time_budget_sec must be a finite float")
        if float(time_budget_sec) > 0:
            effective_time_budget = float(time_budget_sec)
    _require_bool_arg("skip_backing", skip_backing)
    _require_bool_arg("skip_dereverb", skip_dereverb)
    effective_backing_gain_db = round(_clamp_backing_gain_db(backing_gain_db), 1)
    effective_svc_steps = _validate_svc_steps(svc_steps)
    if isinstance(svc_cfg, bool) or not math.isfinite(float(svc_cfg)):
        raise ValueError("svc_cfg must be a finite float")
    effective_svc_cfg = max(0.0, min(1.5, float(svc_cfg)))

    if engine is None or not str(engine).strip():
        resolved_engine = "rvc" if (pth_path is not None and ref_audio is None) else "dual"
    else:
        resolved_engine = _validate_cover_engine(engine)
    target_engines: tuple[str, ...] = (
        DUAL_ENGINE_ORDER if resolved_engine == "dual" else (resolved_engine,)
    )
    uses_rvc = "rvc" in target_engines
    uses_svc = any(e in {"yingmusic_svc", "seed_vc"} for e in target_engines)

    if not source_audio.is_file():
        raise FileNotFoundError(f"Source song audio not found: {source_audio}")
    if uses_rvc:
        if pth_path is None or not pth_path.is_file():
            raise FileNotFoundError(f"RVC .pth model not found: {pth_path}")
        if index_path is None or not index_path.is_file():
            raise FileNotFoundError(f"RVC .index file not found: {index_path}")
    if uses_svc:
        if ref_audio is None or not ref_audio.is_file():
            raise FileNotFoundError(f"SVC reference voice audio not found: {ref_audio}")

    work_cover = DEFAULT_WORK_DIR / "cover_work"
    if work_cover.exists():
        shutil.rmtree(work_cover)
    work_cover.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    source_wav = work_cover / "source.wav"
    log(f"Normalizing source audio {source_audio} -> {source_wav}...")
    _run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(source_audio),
            "-ar",
            "44100",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(source_wav),
        ]
    )
    total_duration = _probe_duration_sec(source_wav)
    log(f"Source track duration: {total_duration:.2f}s (engine={resolved_engine})")

    ref_wav: Path | None = None
    if uses_svc and ref_audio is not None:
        ref_wav = _normalize_ref_voice(ref_audio, work_cover / "ref_44k.wav")

    sep_py = str(sep_venv / "bin" / "python")
    rvc_py = str(rvc_venv / "bin" / "python")
    svc_py = str(svc_venv / "bin" / "python")

    # Shared separation ONCE; SVC consumes clean BS-RoFormer lead vocal directly (no dereverb).
    effective_skip_dereverb = skip_dereverb if uses_rvc else True
    log("Separating vocals and instrumental (shared BS-RoFormer pass)...")
    lead_vocals_wav, inst_wav, backing_vocals_wav = _separate_clean_lead_vocals(
        sep_py,
        source_wav,
        work_cover,
        label="cover",
        skip_backing=skip_backing,
        skip_dereverb=effective_skip_dereverb,
    )

    clamped_dur = round(max(5.0, min(56.0, float(duration_sec))), 2)
    if total_duration > 0:
        clamped_dur = round(min(clamped_dur, max(5.0, total_duration)), 2)

    segments: list[dict[str, Any]] = []
    if str(start_sec).strip().lower() == "auto":
        if normalize_zh_text(chorus_anchor):
            segments = _transcribe_for_chorus(sep_py, lead_vocals_wav)
            if segments:
                (out_dir / "lyrics_timestamps.json").write_text(
                    json.dumps(segments, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        else:
            log(
                "Skipping faster-whisper transcription (no chorus_anchor provided); "
                "using DSP vocal RMS chorus detection."
            )
        chosen_start, start_reason = find_chorus_start_sec(
            segments,
            chorus_anchor,
            fallback_start_sec,
            total_duration,
            clamped_dur,
            vocal_wav=lead_vocals_wav,
        )
    else:
        chosen_start = _clamp_start(float(start_sec), total_duration, clamped_dur)
        start_reason = "explicit"

    candidates: list[dict[str, Any]] = []
    candidate_paths: dict[str, tuple[Path, Path]] = {}
    first_exc: Exception | None = None
    lead_orig_db = _detect_mean_volume_db(lead_vocals_wav)

    for eng in target_engines:
        succeeded_so_far = [c for c in candidates if c["status"] == "succeeded"]
        if succeeded_so_far and effective_time_budget is not None:
            elapsed_cover = max(0.0, time.monotonic() - cover_started_monotonic)
            remaining_sec = effective_time_budget - elapsed_cover
            prev_elapsed = max(float(c.get("elapsed_sec") or 0.0) for c in succeeded_so_far)
            est_needed_sec = max(
                DUAL_SECOND_ENGINE_MIN_BUDGET_SEC,
                prev_elapsed * DUAL_SECOND_ENGINE_TIME_FACTOR,
            )
            min_required_sec = DUAL_UPLOAD_RESERVE_SEC + est_needed_sec
            if remaining_sec < min_required_sec:
                msg = (
                    f"Skipped {eng}: remaining budget {remaining_sec:.0f}s < "
                    f"required {min_required_sec:.0f}s "
                    f"(est={est_needed_sec:.0f}s + upload_reserve={DUAL_UPLOAD_RESERVE_SEC:.0f}s); "
                    "delivering completed primary candidate."
                )
                log(f"[{eng}] {msg}")
                candidates.append(
                    {
                        "key": eng,
                        "engine": eng,
                        "status": "failed",
                        "error_code": "time_budget_exceeded",
                        "error": msg[:200],
                        "digest": "",
                        "byte_size": 0,
                        "full_byte_size": 0,
                        "duration_ms": 0,
                        "drive_chorus_id": "",
                        "drive_full_id": "",
                        "chorus_filename": "",
                        "full_filename": "",
                        "loudness_gain_db": 0.0,
                        "elapsed_sec": 0.0,
                        "acoustic_metrics": {},
                    }
                )
                continue
        started_t = time.monotonic()
        try:
            if eng == "rvc":
                assert pth_path is not None and index_path is not None
                converted_wav = _run_rvc_inference(
                    rvc_py,
                    applio_dir=applio_dir,
                    vocals_wav=lead_vocals_wav,
                    converted_wav=work_cover / "vocals_hakimi.wav",
                    pth_path=pth_path,
                    index_path=index_path,
                    pitch=pitch,
                    index_rate=index_rate,
                    volume_envelope=volume_envelope,
                    protect=protect,
                )
            elif eng == "seed_vc":
                assert ref_wav is not None
                converted_wav = _run_seed_vc_inference(
                    svc_py,
                    seed_vc_dir=seed_vc_dir,
                    hf_cache_dir=svc_hf_cache,
                    vocals_wav=lead_vocals_wav,
                    ref_wav=ref_wav,
                    work_dir=work_cover,
                    steps=effective_svc_steps,
                    cfg=effective_svc_cfg,
                    pitch=pitch,
                )
            elif eng == "yingmusic_svc":
                assert ref_wav is not None
                converted_wav = _run_yingmusic_svc_inference(
                    svc_py,
                    yingmusic_dir=yingmusic_dir,
                    hf_cache_dir=svc_hf_cache,
                    vocals_wav=lead_vocals_wav,
                    ref_wav=ref_wav,
                    work_dir=work_cover,
                    steps=effective_svc_steps,
                    cfg=effective_svc_cfg,
                )
            else:
                raise ValueError(f"Unsupported engine: {eng!r}")

            full_mp3, chorus_mp3, gain_db, metrics = _mix_and_slice_candidate(
                engine_key=eng,
                converted_wav=converted_wav,
                lead_vocals_wav=lead_vocals_wav,
                inst_wav=inst_wav,
                backing_vocals_wav=backing_vocals_wav,
                effective_backing_gain_db=effective_backing_gain_db,
                skip_backing=skip_backing,
                chosen_start=chosen_start,
                clamped_dur=clamped_dur,
                chunk_mb=chunk_mb,
                work_cover=work_cover,
                out_dir=out_dir,
                chunks_dir=chunks_dir,
                orig_db=lead_orig_db,
                skip_chunk_split=skip_chunk_split,
            )
            try:
                chorus_dur_ms = int(round(_probe_duration_sec(chorus_mp3) * 1000.0))
            except Exception:
                chorus_dur_ms = int(round(clamped_dur * 1000.0))
            elapsed_sec = round(max(0.0, time.monotonic() - started_t), 2)
            cand_entry = {
                "key": eng,
                "engine": eng,
                "status": "succeeded",
                "error_code": None,
                "error": None,
                "digest": sha256_file(chorus_mp3),
                "byte_size": chorus_mp3.stat().st_size,
                "full_byte_size": full_mp3.stat().st_size,
                "duration_ms": chorus_dur_ms,
                "drive_chorus_id": "",
                "drive_full_id": "",
                "chorus_filename": chorus_mp3.name,
                "full_filename": full_mp3.name,
                "local_chorus_file": chorus_mp3.name,
                "local_full_file": full_mp3.name,
                "chorus_chunk_dir": str(chunks_dir / f"cover_{eng}_chorus"),
                "full_chunk_dir": str(chunks_dir / f"cover_{eng}_full"),
                "loudness_gain_db": round(gain_db, 2),
                "elapsed_sec": elapsed_sec,
                "acoustic_metrics": metrics,
            }
            candidates.append(cand_entry)
            candidate_paths[eng] = (full_mp3, chorus_mp3)
        except Exception as exc:
            if first_exc is None:
                first_exc = exc
            safe_err = scrub_secrets(f"{type(exc).__name__}: {exc}")[:200]
            log(f"[{eng}] Candidate failed (isolated): {safe_err}")
            candidates.append(
                {
                    "key": eng,
                    "engine": eng,
                    "status": "failed",
                    "error_code": f"{eng}_failed",
                    "error": safe_err,
                    "digest": "",
                    "byte_size": 0,
                    "full_byte_size": 0,
                    "duration_ms": 0,
                    "drive_chorus_id": "",
                    "drive_full_id": "",
                    "chorus_filename": "",
                    "full_filename": "",
                    "loudness_gain_db": 0.0,
                    "elapsed_sec": round(max(0.0, time.monotonic() - started_t), 2),
                    "acoustic_metrics": {},
                }
            )

    succeeded = [c for c in candidates if c["status"] == "succeeded"]
    if not succeeded:
        if resolved_engine == "rvc" and first_exc is not None:
            raise first_exc
        summary = "; ".join(f"{c['engine']}={c['error']}" for c in candidates)
        raise RuntimeError(f"svc_all_engines_failed:{summary[:240]}")

    primary = next(
        (c for pref in CANDIDATE_PRIORITY for c in succeeded if c["engine"] == pref),
        succeeded[0],
    )
    primary_eng = str(primary["engine"])
    primary_full, primary_chorus = candidate_paths[primary_eng]
    cover_full_mp3 = out_dir / "cover_full.mp3"
    cover_chorus_mp3 = out_dir / "cover_chorus.mp3"
    shutil.copy2(primary_full, cover_full_mp3)
    shutil.copy2(primary_chorus, cover_chorus_mp3)

    meta = {
        "engine_requested": resolved_engine,
        "engine_used": primary_eng,
        "ref_voice": ref_audio.name if ref_audio is not None else "",
        "svc_steps": effective_svc_steps if uses_svc else None,
        "svc_cfg": effective_svc_cfg if uses_svc else None,
        "source_duration_sec": round(total_duration, 2),
        "chorus_start_sec": chosen_start,
        "chorus_duration_sec": clamped_dur,
        "chorus_start_reason": start_reason,
        "pitch": pitch,
        "index_rate": index_rate,
        "protect": protect,
        "volume_envelope": volume_envelope,
        "loudness_gain_db": primary["loudness_gain_db"],
        "backing_gain_db": effective_backing_gain_db,
        "skip_backing": skip_backing,
        "skip_dereverb": skip_dereverb,
        "karaoke_backing_separated": backing_vocals_wav is not None,
        "auto_pipeline_split": True,
        "cover_full_bytes": cover_full_mp3.stat().st_size,
        "cover_chorus_bytes": cover_chorus_mp3.stat().st_size,
        "candidates": candidates,
    }
    (out_dir / "cover_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if not skip_chunk_split:
        split_file(cover_full_mp3, chunks_dir / "cover_full", chunk_mb=chunk_mb)
        split_file(cover_chorus_mp3, chunks_dir / "cover_chorus", chunk_mb=chunk_mb)
    log(
        f"Cover ready: engine={resolved_engine} used={primary_eng} "
        f"ok={len(succeeded)}/{len(candidates)} start={chosen_start}s "
        f"dur={clamped_dur}s ({start_reason})"
    )
    return meta


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be finite")
    return val


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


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


def _escape_drive_q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _drive_find_file_in_folder(
    access_token: str,
    folder_id: str,
    filename: str,
) -> dict[str, Any] | None:
    clean_folder = re.sub(r"[^A-Za-z0-9_-]", "", folder_id.strip())
    if not clean_folder or clean_folder != folder_id.strip():
        raise ValueError("Invalid Drive folder ID")
    q = (
        f"'{_escape_drive_q(clean_folder)}' in parents "
        f"and name = '{_escape_drive_q(filename)}' "
        "and mimeType != 'application/vnd.google-apps.folder' and trashed = false"
    )
    query = urllib.parse.urlencode(
        {
            "q": q,
            "fields": "files(id,name,size,modifiedTime,appProperties)",
            "pageSize": "5",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
    )
    req = urllib.request.Request(
        f"https://www.googleapis.com/drive/v3/files?{query}",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    with _drive_urlopen(req, timeout=30.0) as resp:
        data = json.loads(resp.read(1_048_576).decode("utf-8"))
    files = data.get("files") or []
    if not files:
        return None
    first = files[0]
    return {
        "id": str(first["id"]),
        "name": str(first.get("name") or filename),
        "size": int(first["size"]) if str(first.get("size") or "").isdigit() else 0,
        "app_properties": dict(first.get("appProperties") or {}),
    }


def _drive_download_json(
    access_token: str,
    file_id: str,
    *,
    max_bytes: int = 262_144,
) -> dict[str, Any]:
    clean_id = re.sub(r"[^A-Za-z0-9_-]", "", file_id.strip())
    if not clean_id or clean_id != file_id.strip():
        raise ValueError("Invalid Drive file ID")
    url = f"https://www.googleapis.com/drive/v3/files/{clean_id}?alt=media&supportsAllDrives=true"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
    with _drive_urlopen(req, timeout=30.0) as resp:
        raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("Drive JSON file exceeded limit")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Drive JSON payload is not an object")
    return parsed


def _drive_download_to_path(access_token: str, file_id: str, dest_path: Path) -> Path:
    """Download a Drive file directly from Colab using a short-lived Bearer token."""
    clean_id = re.sub(r"[^A-Za-z0-9_-]", "", file_id.strip())
    if not clean_id or clean_id != file_id.strip():
        raise ValueError("Invalid Drive file ID")
    url = f"https://www.googleapis.com/drive/v3/files/{clean_id}?alt=media&supportsAllDrives=true"
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
    for attempt in range(_DRIVE_MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
        try:
            with _drive_urlopen(req, timeout=180.0) as resp, tmp_path.open("wb") as handle:
                while chunk := resp.read(1024 * 1024):
                    handle.write(chunk)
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
    log(f"Direct Drive download complete -> {dest_path} ({dest_path.stat().st_size} B)")
    return dest_path


def _drive_upload_from_path(
    access_token: str,
    folder_id: str,
    local_path: Path,
    drive_name: str,
    mime_type: str,
    *,
    replace_existing: bool = False,
    app_properties: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Upload a local artifact directly from Colab to Google Drive using bounded streaming."""
    clean_folder = re.sub(r"[^A-Za-z0-9_-]", "", folder_id.strip())
    if not clean_folder or clean_folder != folder_id.strip():
        raise ValueError("Invalid Drive folder ID")
    total = local_path.stat().st_size
    if total <= 0:
        raise ValueError(f"Cannot upload empty file: {local_path}")

    existing_id: str | None = None
    if replace_existing:
        existing = _drive_find_file_in_folder(access_token, clean_folder, drive_name)
        if existing is not None:
            existing_id = existing["id"]

    meta_obj: dict[str, Any] = {"name": drive_name}
    if existing_id is None:
        meta_obj["parents"] = [clean_folder]
    if app_properties:
        meta_obj["appProperties"] = {
            str(k)[:40]: str(v)[:120] for k, v in app_properties.items() if k and v is not None
        }

    if total <= 4 * 1024 * 1024:
        data = local_path.read_bytes()
        if existing_id is not None:
            req = urllib.request.Request(
                f"https://www.googleapis.com/upload/drive/v3/files/{existing_id}"
                "?uploadType=media&supportsAllDrives=true&fields=id,name,size",
                data=data,
                method="PATCH",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": mime_type,
                },
            )
            with _drive_urlopen(req, timeout=120.0) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        else:
            boundary = f"hakimi_{uuid.uuid4().hex}"
            meta = json.dumps(meta_obj, ensure_ascii=False).encode("utf-8")
            meta_hdr = (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            ).encode()
            body = b"".join(
                [
                    meta_hdr,
                    meta,
                    f"\r\n--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n".encode(),
                    data,
                    f"\r\n--{boundary}--\r\n".encode(),
                ]
            )
            req = urllib.request.Request(
                "https://www.googleapis.com/upload/drive/v3/files"
                "?uploadType=multipart&supportsAllDrives=true&fields=id,name,size",
                data=body,
                method="POST",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": f"multipart/related; boundary={boundary}",
                },
            )
            with _drive_urlopen(req, timeout=120.0) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        log(f"Direct Drive upload complete: {drive_name} ({total} B)")
        return {
            "file_id": str(result["id"]),
            "name": str(result.get("name") or drive_name),
            "size": total,
        }

    init_method = "PATCH" if existing_id else "POST"
    init_base = (
        f"https://www.googleapis.com/upload/drive/v3/files/{existing_id}"
        if existing_id
        else "https://www.googleapis.com/upload/drive/v3/files"
    )
    init_req = urllib.request.Request(
        f"{init_base}?uploadType=resumable&supportsAllDrives=true&fields=id,name,size",
        data=json.dumps(meta_obj, ensure_ascii=False).encode("utf-8"),
        method=init_method,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(total),
        },
    )
    with _drive_urlopen(init_req, timeout=60.0) as resp:
        upload_url = resp.headers.get("Location", "")
    if not upload_url.startswith("https://www.googleapis.com/"):
        raise RuntimeError("Drive resumable upload init returned invalid Location")

    chunk_size = 4 * 1024 * 1024
    offset = 0
    with local_path.open("rb") as handle:
        while offset < total:
            end = min(total, offset + chunk_size)
            expected_len = end - offset
            if handle.tell() != offset:
                handle.seek(offset)
            chunk = handle.read(expected_len)
            if len(chunk) != expected_len:
                raise RuntimeError("Short read during Drive resumable upload")
            put_req = urllib.request.Request(
                upload_url,
                data=chunk,
                method="PUT",
                headers={
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end - 1}/{total}",
                    "Content-Type": mime_type,
                },
            )
            try:
                with _drive_urlopen(put_req, timeout=180.0) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
                    log(f"Direct Drive upload complete: {drive_name} ({total} B)")
                    return {
                        "file_id": str(result["id"]),
                        "name": str(result.get("name") or drive_name),
                        "size": total,
                    }
            except urllib.error.HTTPError as exc:
                if exc.code == 308:
                    offset = end
                    continue
                raise
    raise RuntimeError("Direct Drive resumable upload ended without completion")


def _drive_upload_json(
    access_token: str,
    folder_id: str,
    filename: str,
    payload: dict[str, Any],
    *,
    replace_existing: bool = True,
    app_properties: dict[str, str] | None = None,
) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(prefix="hakimi_json_", suffix=".json", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        tmp.write(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    try:
        return _drive_upload_from_path(
            access_token,
            folder_id,
            tmp_path,
            filename,
            "application/json",
            replace_existing=replace_existing,
            app_properties=app_properties,
        )
    finally:
        tmp_path.unlink(missing_ok=True)


def _download_drive_model_if_needed(
    access_token: str,
    file_id: str,
    dest_path: Path,
) -> bool:
    """Download model file directly from Drive unless warm VM already holds the exact file_id."""
    marker = dest_path.with_suffix(dest_path.suffix + ".drive_id")
    if (
        dest_path.is_file()
        and dest_path.stat().st_size > 0
        and marker.is_file()
        and marker.read_text(encoding="utf-8").strip() == file_id
    ):
        log(f"Reusing warm model artifact already present: {dest_path.name}")
        return False
    _drive_download_to_path(access_token, file_id, dest_path)
    marker.write_text(file_id, encoding="utf-8")
    return True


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


def _dispatch_env(action: str, drive_token: str | None = None) -> None:
    if drive_token is None:
        file_token = _consume_remote_secrets_file()
        env_token = os.environ.pop("HAKIMI_DRIVE_ACCESS_TOKEN", "").strip()
        token = file_token or env_token
    else:
        token = drive_token
    registered = bool(token and token not in _ACTIVE_SECRETS)
    if registered:
        _ACTIVE_SECRETS.add(token)
    try:
        _dispatch_env_inner(action, token)
    except Exception as exc:
        safe_msg = scrub_secrets(exc)
        if safe_msg != str(exc):
            raise RuntimeError(safe_msg) from None
        raise
    finally:
        if registered:
            _ACTIVE_SECRETS.discard(token)


def _handle_env_reassemble(_drive_token: str) -> None:
    reassemble_chunks(
        Path(os.environ["HAKIMI_CHUNK_DIR"]),
        Path(os.environ["HAKIMI_OUTPUT_PATH"]),
        os.environ.get("HAKIMI_EXPECTED_SHA256", ""),
    )


def _handle_env_split(_drive_token: str) -> None:
    split_file(
        Path(os.environ["HAKIMI_INPUT_PATH"]),
        Path(os.environ["HAKIMI_CHUNK_DIR"]),
        _env_int("HAKIMI_CHUNK_MB", 6),
    )


def _handle_env_setup(drive_token: str) -> None:
    cache_status = action_setup(
        force=_env_bool("HAKIMI_FORCE", False),
        mode=os.environ.get("HAKIMI_SETUP_MODE", "all").strip().lower() or "all",
        drive_token=drive_token,
        cache_folder_id=os.environ.get("HAKIMI_CACHE_FOLDER_ID", "").strip(),
        cache_weights_file_id=os.environ.get("HAKIMI_CACHE_WEIGHTS_FILE_ID", "").strip(),
        cache_weights_sha256=os.environ.get("HAKIMI_CACHE_WEIGHTS_SHA256", "").strip(),
        cache_venv_enabled=_env_bool("HAKIMI_CACHE_VENV_ENABLED", False),
        cache_venv_file_id=os.environ.get("HAKIMI_CACHE_VENV_FILE_ID", "").strip(),
        cache_venv_sha256=os.environ.get("HAKIMI_CACHE_VENV_SHA256", "").strip(),
        cache_venv_fingerprint=os.environ.get("HAKIMI_CACHE_VENV_FINGERPRINT", "").strip(),
        cache_writeback=_env_bool("HAKIMI_CACHE_WRITEBACK", False),
    )
    print(CACHE_STATUS_PREFIX + json.dumps(cache_status, ensure_ascii=False), flush=True)


def _upload_train_outputs_to_drive(
    drive_token: str,
    models_folder: str,
    final_pth: Path,
    final_idx: Path,
) -> None:
    try:
        pth_sha = sha256_file(final_pth)
        idx_sha = sha256_file(final_idx)
        pth_up = _drive_upload_from_path(
            drive_token,
            models_folder,
            final_pth,
            final_pth.name,
            "application/octet-stream",
            replace_existing=True,
            app_properties={"hakimi_songs_role": "models"},
        )
        idx_up = _drive_upload_from_path(
            drive_token,
            models_folder,
            final_idx,
            final_idx.name,
            "application/octet-stream",
            replace_existing=True,
            app_properties={"hakimi_songs_role": "models"},
        )
        pth_up["sha256"] = pth_sha
        idx_up["sha256"] = idx_sha
        print(
            DRIVE_OUTPUTS_PREFIX + json.dumps({"pth": pth_up, "index": idx_up}, ensure_ascii=False),
            flush=True,
        )
    except Exception as exc:
        log(
            "Warning: direct Drive train upload failed "
            f"({type(exc).__name__}: {exc}); host will fall back to chunk download."
        )


def _handle_env_train(drive_token: str) -> None:
    final_pth, final_idx = action_train(
        model_name=os.environ.get("HAKIMI_MODEL_NAME", "hakimi"),
        dataset_tar=Path(os.environ.get("HAKIMI_DATASET_TAR", "/content/work/dataset.tar.gz")),
        epochs=_env_int("HAKIMI_EPOCHS", 150),
        save_every=_env_int("HAKIMI_SAVE_EVERY", 30),
        batch_size=_env_int("HAKIMI_BATCH_SIZE", 12),
        sample_rate=_env_int("HAKIMI_SAMPLE_RATE", 48000),
        chunk_mb=_env_int("HAKIMI_CHUNK_MB", 6),
    )
    models_folder = os.environ.get("HAKIMI_DRIVE_MODELS_FOLDER_ID", "").strip()
    if drive_token and models_folder:
        _upload_train_outputs_to_drive(drive_token, models_folder, final_pth, final_idx)


def _download_cover_direct_inputs(
    drive_token: str,
    *,
    source_path: Path,
    pth_path: Path,
    index_path: Path,
    ref_audio: Path | None,
) -> list[str]:
    direct_inputs: list[str] = []
    if not drive_token:
        return direct_inputs
    dl_targets: list[tuple[str, str, Path, bool]] = [
        ("HAKIMI_DRIVE_SOURCE_FILE_ID", "source", source_path, False),
        ("HAKIMI_DRIVE_PTH_FILE_ID", "pth", pth_path, True),
        ("HAKIMI_DRIVE_INDEX_FILE_ID", "index", index_path, True),
    ]
    if ref_audio is not None:
        dl_targets.append(("HAKIMI_DRIVE_REF_VOICE_FILE_ID", "ref_audio", ref_audio, True))
    for env_key, target_name, dest, is_model in dl_targets:
        fid = os.environ.get(env_key, "").strip()
        if not fid:
            continue
        try:
            if is_model:
                _download_drive_model_if_needed(drive_token, fid, dest)
            else:
                _drive_download_to_path(drive_token, fid, dest)
            direct_inputs.append(target_name)
        except Exception as exc:
            err_payload = {
                "stage": "input_download",
                "target": target_name,
                "error": scrub_secrets(f"{type(exc).__name__}: {exc}")[:160],
            }
            print(
                DRIVE_DIRECT_ERROR_PREFIX + json.dumps(err_payload, ensure_ascii=False),
                flush=True,
            )
            raise RuntimeError(
                f"drive_direct_input_failed:{target_name}:{type(exc).__name__}"
            ) from None
    return direct_inputs


def _resolve_cover_duration_ms(
    chorus_path: Path,
    *,
    known_duration_ms: Any = None,
    fallback_dur_sec: float = 50.0,
) -> int:
    if (
        isinstance(known_duration_ms, (int, float))
        and not isinstance(known_duration_ms, bool)
        and int(known_duration_ms) > 0
    ):
        return int(known_duration_ms)
    try:
        return int(round(_probe_duration_sec(chorus_path) * 1000.0))
    except Exception:
        return int(round(fallback_dur_sec * 1000.0))


def _upload_single_cover_pair(
    drive_token: str,
    songs_folder: str,
    *,
    chorus_path: Path,
    full_path: Path,
    prefix: str,
    song_title: str,
    engine: str,
    include_engine_in_name: bool,
    known_sha: str = "",
    known_dur_ms: Any = None,
    fallback_dur_sec: float = 50.0,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    chorus_sha = known_sha or sha256_file(chorus_path)
    chorus_size = chorus_path.stat().st_size
    full_size = full_path.stat().st_size
    chorus_dur_ms = _resolve_cover_duration_ms(
        chorus_path,
        known_duration_ms=known_dur_ms,
        fallback_dur_sec=fallback_dur_sec,
    )
    name_base = (
        f"{prefix}_{engine}_{chorus_sha[:8]}"
        if (include_engine_in_name and engine)
        else f"{prefix}_{chorus_sha[:8]}"
    )
    chorus_name = f"{name_base}_chorus.mp3"
    full_name = f"{name_base}_full.mp3"
    base_props: dict[str, str] = {"hakimi_songs_role": "songs", "song_title": song_title}
    if engine:
        base_props["engine"] = engine

    chorus_up = _drive_upload_from_path(
        drive_token,
        songs_folder,
        chorus_path,
        chorus_name,
        "audio/mpeg",
        replace_existing=True,
        app_properties={**base_props, "kind": "chorus"},
    )
    chorus_up["sha256"] = chorus_sha
    chorus_up["size"] = chorus_size
    chorus_up["duration_ms"] = chorus_dur_ms
    full_up = _drive_upload_from_path(
        drive_token,
        songs_folder,
        full_path,
        full_name,
        "audio/mpeg",
        replace_existing=True,
        app_properties={**base_props, "kind": "full"},
    )
    cand_fields = {
        "digest": chorus_sha,
        "byte_size": chorus_size,
        "full_byte_size": full_size,
        "duration_ms": chorus_dur_ms,
        "drive_chorus_id": str(chorus_up["file_id"]),
        "drive_full_id": str(full_up["file_id"]),
        "chorus_filename": chorus_name,
        "full_filename": full_name,
    }
    return chorus_up, full_up, cand_fields


def _generate_cover_fallback_chunks(meta: dict[str, Any], chunk_mb: int) -> None:
    """Lazily generate WS chunks only on Drive Direct upload failure."""
    for filename, chunk_name in (
        ("cover_full.mp3", "cover_full"),
        ("cover_chorus.mp3", "cover_chorus"),
    ):
        src = DEFAULT_OUT_DIR / filename
        if src.is_file():
            split_file(src, DEFAULT_CHUNKS_DIR / chunk_name, chunk_mb=chunk_mb)
    for cand in meta.get("candidates") or ():
        if not isinstance(cand, dict) or cand.get("status") != "succeeded":
            continue
        eng = str(cand.get("engine") or "").strip()
        if not eng:
            continue
        for kind, field_name in (("full", "local_full_file"), ("chorus", "local_chorus_file")):
            src = DEFAULT_OUT_DIR / str(cand.get(field_name) or f"cover_{eng}_{kind}.mp3")
            if src.is_file():
                split_file(src, DEFAULT_CHUNKS_DIR / f"cover_{eng}_{kind}", chunk_mb=chunk_mb)


def _upload_cover_candidate_list(
    drive_token: str,
    songs_folder: str,
    cands_list: list[dict[str, Any]],
    *,
    prefix: str,
    song_title: str,
    primary_eng: str,
    fallback_dur: float,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None]:
    strip_keys = frozenset(
        {"local_chorus_file", "local_full_file", "chorus_chunk_dir", "full_chunk_dir"}
    )
    single_legacy_rvc = len(cands_list) == 1 and str(cands_list[0].get("engine") or "") == "rvc"
    uploaded: list[dict[str, Any]] = []
    primary_chorus_up: dict[str, Any] | None = None
    primary_full_up: dict[str, Any] | None = None

    for cand in cands_list:
        cand_copy = {k: v for k, v in cand.items() if k not in strip_keys}
        if cand.get("status") != "succeeded":
            uploaded.append(cand_copy)
            continue
        eng = str(cand.get("engine") or "rvc")
        c_chorus_up, c_full_up, fields = _upload_single_cover_pair(
            drive_token,
            songs_folder,
            chorus_path=DEFAULT_OUT_DIR
            / str(cand.get("local_chorus_file") or f"cover_{eng}_chorus.mp3"),
            full_path=DEFAULT_OUT_DIR / str(cand.get("local_full_file") or f"cover_{eng}_full.mp3"),
            prefix=prefix,
            song_title=song_title,
            engine=eng,
            include_engine_in_name=not single_legacy_rvc,
            known_sha=str(cand.get("digest") or ""),
            known_dur_ms=cand.get("duration_ms"),
            fallback_dur_sec=fallback_dur,
        )
        cand_copy.update(fields)
        uploaded.append(cand_copy)
        if primary_chorus_up is None or eng == primary_eng:
            primary_chorus_up = c_chorus_up
            primary_full_up = c_full_up
    return uploaded, primary_chorus_up, primary_full_up


def _upload_cover_outputs_to_drive(
    drive_token: str,
    songs_folder: str,
    meta: dict[str, Any],
    direct_inputs: list[str],
    *,
    chunk_mb: int,
) -> None:
    try:
        raw_prefix = os.environ.get("HAKIMI_COVER_PREFIX", "cover").strip()
        prefix = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", raw_prefix).strip("_") or "cover"
        song_title = os.environ.get("HAKIMI_SONG_TITLE", raw_prefix).strip()[:80]
        fallback_dur = float(meta.get("chorus_duration_sec", 50.0))
        raw_cands = meta.get("candidates")
        cands_list = list(raw_cands) if isinstance(raw_cands, list) and raw_cands else []

        if cands_list:
            uploaded_candidates, primary_chorus_up, primary_full_up = _upload_cover_candidate_list(
                drive_token,
                songs_folder,
                cands_list,
                prefix=prefix,
                song_title=song_title,
                primary_eng=str(meta.get("engine_used") or ""),
                fallback_dur=fallback_dur,
            )
        else:
            uploaded_candidates = []
            primary_chorus_up, primary_full_up, _ = _upload_single_cover_pair(
                drive_token,
                songs_folder,
                chorus_path=DEFAULT_OUT_DIR / "cover_chorus.mp3",
                full_path=DEFAULT_OUT_DIR / "cover_full.mp3",
                prefix=prefix,
                song_title=song_title,
                engine="",
                include_engine_in_name=False,
                fallback_dur_sec=fallback_dur,
            )

        out_meta = dict(meta)
        if uploaded_candidates:
            out_meta["candidates"] = uploaded_candidates
        payload_json = json.dumps(
            {
                "full": primary_full_up or {},
                "chorus": primary_chorus_up or {},
                "candidates": uploaded_candidates,
                "meta": out_meta,
                "drive_direct_inputs": direct_inputs,
            },
            ensure_ascii=False,
        )
        print(DRIVE_OUTPUTS_PREFIX + payload_json, flush=True)
    except Exception as exc:
        log(
            "Warning: direct Drive cover upload failed "
            f"({type(exc).__name__}: {exc}); generating WS fallback chunks."
        )
        _generate_cover_fallback_chunks(meta, chunk_mb)


def _maybe_writeback_cover_weight_cache(
    drive_token: str,
    meta: dict[str, Any],
    raw_engine: str,
    *,
    remaining_budget_sec: float | None = None,
) -> None:
    cache_folder = os.environ.get("HAKIMI_CACHE_FOLDER_ID", "").strip()
    if not (
        drive_token
        and cache_folder
        and _env_bool("HAKIMI_CACHE_WRITEBACK", False)
        and _env_bool("HAKIMI_CACHE_WEIGHTS_WRITEBACK_AFTER_COVER", False)
    ):
        return
    if any(
        isinstance(c, dict) and c.get("error_code") == "time_budget_exceeded"
        for c in (meta.get("candidates") or ())
    ):
        log("Skipping post-cover weight cache writeback due to tight job time budget.")
        return
    if remaining_budget_sec is not None and remaining_budget_sec < POST_COVER_CACHE_MIN_BUDGET_SEC:
        log(
            "Skipping post-cover weight cache writeback "
            f"(remaining time budget {remaining_budget_sec:.0f}s < "
            f"{POST_COVER_CACHE_MIN_BUDGET_SEC:.0f}s)."
        )
        return
    eff_req_engine = str(meta.get("engine_requested") or raw_engine or "dual").strip().lower()
    if eff_req_engine == "rvc":
        if not _has_applio_pretrained_weights(DEFAULT_APPLIO_DIR, mode="cover"):
            return
        w_key = compute_weight_cache_key("cover")
        written = _writeback_drive_cache(
            "rvc_weights",
            drive_token=drive_token,
            cache_folder_id=cache_folder,
            cache_key=w_key,
            applio_dir=DEFAULT_APPLIO_DIR,
            sep_models_dir=DEFAULT_SEP_MODELS_DIR,
            work_dir=DEFAULT_WORK_DIR,
        )
    else:
        include_svc_hf = _env_bool("HAKIMI_CACHE_INCLUDE_SVC_HF", False)
        has_weights = (
            _has_svc_cached_weights(DEFAULT_SEP_MODELS_DIR, DEFAULT_SVC_HF_CACHE)
            if include_svc_hf
            else bool(_collect_weight_entries(DEFAULT_SEP_MODELS_DIR, "sep_models"))
        )
        if not has_weights:
            return
        w_key = compute_weight_cache_key("svc")
        written = _writeback_drive_cache(
            "svc_weights",
            drive_token=drive_token,
            cache_folder_id=cache_folder,
            cache_key=w_key,
            sep_models_dir=DEFAULT_SEP_MODELS_DIR,
            svc_hf_cache=DEFAULT_SVC_HF_CACHE,
            work_dir=DEFAULT_WORK_DIR,
            include_svc_hf_cache=include_svc_hf,
        )
    print(
        CACHE_STATUS_PREFIX
        + json.dumps(
            {"weight_cache_key": w_key, "weight_cache_written": written}, ensure_ascii=False
        ),
        flush=True,
    )


def _handle_env_cover(drive_token: str) -> None:
    cover_started = time.monotonic()
    source_path = Path(os.environ.get("HAKIMI_SOURCE_AUDIO", "/content/work/source_song"))
    raw_engine = os.environ.get("HAKIMI_COVER_ENGINE", "").strip().lower()
    pth_env = os.environ.get("HAKIMI_PTH_PATH", "").strip()
    index_env = os.environ.get("HAKIMI_INDEX_PATH", "").strip()
    ref_env = os.environ.get("HAKIMI_REF_AUDIO", "").strip()
    drive_ref_fid = os.environ.get("HAKIMI_DRIVE_REF_VOICE_FILE_ID", "").strip()
    pth_path = Path(pth_env) if pth_env else Path("/content/out/hakimi.pth")
    index_path = Path(index_env) if index_env else Path("/content/out/hakimi.index")
    ref_audio: Path | None = (
        Path(ref_env)
        if ref_env
        else (Path("/content/out/hakimi_ref.wav") if drive_ref_fid else None)
    )
    svc_steps_raw = os.environ.get("HAKIMI_SVC_STEPS", "").strip()
    svc_steps = int(svc_steps_raw) if svc_steps_raw else None
    svc_cfg = _env_float("HAKIMI_SVC_CFG", DEFAULT_SVC_CFG)
    raw_budget = os.environ.get("HAKIMI_COVER_TIME_BUDGET_SEC", "").strip()
    time_budget_sec = _env_float("HAKIMI_COVER_TIME_BUDGET_SEC", 0.0) if raw_budget else None
    effective_budget = time_budget_sec if (time_budget_sec and time_budget_sec > 0) else None

    direct_inputs = _download_cover_direct_inputs(
        drive_token,
        source_path=source_path,
        pth_path=pth_path,
        index_path=index_path,
        ref_audio=ref_audio,
    )
    songs_folder = os.environ.get("HAKIMI_DRIVE_SONGS_FOLDER_ID", "").strip()
    use_direct_outputs = bool(drive_token and songs_folder)
    chunk_mb = _env_int("HAKIMI_CHUNK_MB", 6)
    meta = action_cover(
        source_audio=source_path,
        pth_path=pth_path if (raw_engine == "rvc" or not raw_engine) else None,
        index_path=index_path if (raw_engine == "rvc" or not raw_engine) else None,
        ref_audio=ref_audio,
        engine=raw_engine or None,
        svc_steps=svc_steps,
        svc_cfg=svc_cfg,
        pitch=_env_int("HAKIMI_PITCH", 0),
        index_rate=_env_float("HAKIMI_INDEX_RATE", 0.15),
        protect=_env_float("HAKIMI_PROTECT", 0.42),
        volume_envelope=_env_float("HAKIMI_VOLUME_ENVELOPE", DEFAULT_VOLUME_ENVELOPE),
        backing_gain_db=_clamp_backing_gain_db(
            _env_float("HAKIMI_BACKING_GAIN_DB", DEFAULT_BACKING_GAIN_DB)
        ),
        skip_backing=_env_bool("HAKIMI_SKIP_BACKING", True),
        skip_dereverb=_env_bool("HAKIMI_SKIP_DEREVERB", DEFAULT_SKIP_DEREVERB),
        start_sec=os.environ.get("HAKIMI_START_SEC", "auto"),
        duration_sec=_env_float("HAKIMI_DURATION_SEC", 50.0),
        chorus_anchor=os.environ.get("HAKIMI_CHORUS_ANCHOR", ""),
        fallback_start_sec=_env_float("HAKIMI_FALLBACK_START_SEC", 60.0),
        chunk_mb=chunk_mb,
        skip_chunk_split=use_direct_outputs,
        time_budget_sec=effective_budget,
    )
    if use_direct_outputs:
        _upload_cover_outputs_to_drive(
            drive_token, songs_folder, meta, direct_inputs, chunk_mb=chunk_mb
        )
    remaining_budget_sec = (
        max(0.0, effective_budget - (time.monotonic() - cover_started))
        if effective_budget is not None
        else None
    )
    _maybe_writeback_cover_weight_cache(
        drive_token,
        meta,
        raw_engine,
        remaining_budget_sec=remaining_budget_sec,
    )


_ENV_ACTION_HANDLERS: dict[str, Callable[[str], None]] = {
    "reassemble": _handle_env_reassemble,
    "split": _handle_env_split,
    "setup": _handle_env_setup,
    "train": _handle_env_train,
    "cover": _handle_env_cover,
}


def _dispatch_env_inner(action: str, drive_token: str) -> None:
    handler = _ENV_ACTION_HANDLERS.get(action)
    if handler is None:
        raise ValueError(f"Unsupported HAKIMI_COLAB_ACTION: {action!r}")
    handler(drive_token)


_CLI_ACTION_HANDLERS: dict[str, Callable[[argparse.Namespace], Any]] = {
    "split": lambda a: split_file(a.input, a.chunk_dir, chunk_mb=a.chunk_mb),
    "reassemble": lambda a: reassemble_chunks(
        a.chunk_dir, a.output, a.expected_sha256, remove_chunks=not a.keep_chunks
    ),
    "setup": lambda a: action_setup(force=a.force, mode=a.mode),
    "train": lambda a: action_train(
        model_name=a.model_name,
        dataset_tar=a.dataset_tar,
        epochs=a.epochs,
        save_every=a.save_every,
        batch_size=a.batch_size,
        sample_rate=a.sample_rate,
    ),
    "cover": lambda a: action_cover(
        source_audio=a.source,
        pth_path=a.pth,
        index_path=a.index,
        ref_audio=a.ref_audio,
        engine=a.engine,
        svc_steps=a.svc_steps,
        svc_cfg=a.svc_cfg,
        pitch=a.pitch,
        index_rate=a.index_rate,
        protect=a.protect,
        volume_envelope=a.volume_envelope,
        backing_gain_db=a.backing_gain_db,
        skip_backing=a.skip_backing,
        skip_dereverb=a.skip_dereverb,
        start_sec=a.start,
        duration_sec=a.duration,
        chorus_anchor=a.chorus_anchor,
        fallback_start_sec=a.fallback_start,
    ),
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Colab GPU RVC worker.")
    sub = parser.add_subparsers(dest="action", required=True)

    p_split = sub.add_parser("split")
    p_split.add_argument("--input", type=Path, required=True)
    p_split.add_argument("--chunk-dir", type=Path, required=True)
    p_split.add_argument("--chunk-mb", type=int, default=6)

    p_reasm = sub.add_parser("reassemble")
    p_reasm.add_argument("--chunk-dir", type=Path, required=True)
    p_reasm.add_argument("--output", type=Path, required=True)
    p_reasm.add_argument("--expected-sha256", default="")
    p_reasm.add_argument("--keep-chunks", action="store_true")

    p_setup = sub.add_parser("setup")
    p_setup.add_argument("--force", action="store_true")
    p_setup.add_argument("--mode", default="all")

    p_train = sub.add_parser("train")
    p_train.add_argument("--model-name", default="hakimi")
    p_train.add_argument("--dataset-tar", type=Path, default=DEFAULT_WORK_DIR / "dataset.tar.gz")
    p_train.add_argument("--epochs", type=int, default=150)
    p_train.add_argument("--save-every", type=int, default=30)
    p_train.add_argument("--batch-size", type=int, default=12)
    p_train.add_argument("--sample-rate", type=int, default=48000)

    p_cover = sub.add_parser("cover")
    p_cover.add_argument("--source", type=Path, required=True)
    p_cover.add_argument("--engine", choices=VALID_COVER_ENGINES, default=DEFAULT_COVER_ENGINE)
    p_cover.add_argument("--ref-audio", type=Path, default=None)
    p_cover.add_argument("--svc-steps", type=int, default=None)
    p_cover.add_argument("--svc-cfg", type=float, default=DEFAULT_SVC_CFG)
    p_cover.add_argument("--pth", type=Path, default=None)
    p_cover.add_argument("--index", type=Path, default=None)
    p_cover.add_argument("--pitch", type=int, default=0)
    p_cover.add_argument("--index-rate", type=float, default=0.15)
    p_cover.add_argument("--protect", type=float, default=0.42)
    p_cover.add_argument("--volume-envelope", type=float, default=DEFAULT_VOLUME_ENVELOPE)
    p_cover.add_argument("--backing-gain-db", type=float, default=DEFAULT_BACKING_GAIN_DB)
    p_cover.add_argument("--skip-backing", action=argparse.BooleanOptionalAction, default=True)
    p_cover.add_argument(
        "--skip-dereverb", action=argparse.BooleanOptionalAction, default=DEFAULT_SKIP_DEREVERB
    )
    p_cover.add_argument("--start", default="auto")
    p_cover.add_argument("--duration", type=float, default=50.0)
    p_cover.add_argument("--chorus-anchor", default="")
    p_cover.add_argument("--fallback-start", type=float, default=60.0)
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
            _dispatch_env(env_action, drive_token=drive_token)
        else:
            args = _build_parser().parse_args(effective_argv)
            _CLI_ACTION_HANDLERS[args.action](args)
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
