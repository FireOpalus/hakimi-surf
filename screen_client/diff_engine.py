"""Pure-RAM 0-Token frame differencing, 10s ring buffer, and dual-frame highlight bundler."""

from __future__ import annotations

import base64
import io
import time
from collections import deque
from dataclasses import dataclass

from PIL import Image

_THUMB_SIZE = (64, 36)
_SIG_PIXEL_DELTA = 24


def compute_thumbnail(image: Image.Image) -> bytes:
    """Downscale an image to a compact 64x36 grayscale byte array for fast local diffing."""
    gray = image.convert("L").resize(_THUMB_SIZE, Image.Resampling.BILINEAR)
    return gray.tobytes()


def compute_change_score(prev_thumb: bytes, curr_thumb: bytes) -> float:
    """Compute normalized visual delta in [0.0, 1.0] combining MAD and changed-pixel ratio."""
    if not prev_thumb or not curr_thumb or len(prev_thumb) != len(curr_thumb):
        return 1.0
    total = len(prev_thumb)
    abs_sum = 0
    changed_pixels = 0
    for a, b in zip(prev_thumb, curr_thumb, strict=True):
        diff = a - b if a >= b else b - a
        abs_sum += diff
        if diff >= _SIG_PIXEL_DELTA:
            changed_pixels += 1
    mad_norm = min(1.0, (abs_sum / float(total)) / 64.0)
    ratio = changed_pixels / float(total)
    score = 0.45 * mad_norm + 0.55 * ratio
    return max(0.0, min(1.0, round(score, 4)))


def encode_jpeg_b64(
    image: Image.Image,
    *,
    max_edge: int = 1024,
    quality: int = 78,
) -> str:
    """Resize in memory (<= max_edge), strip metadata, and return base64 JPEG string."""
    rgb = image.convert("RGB")
    w, h = rgb.size
    longest = max(w, h)
    if longest > max_edge and max_edge > 0:
        scale = max_edge / float(longest)
        new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
        rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


@dataclass(frozen=True)
class _RingEntry:
    captured_at: float
    thumb: bytes
    jpeg_b64: str


@dataclass(frozen=True)
class FramePushDecision:
    """Actionable frame bundle emitted by FrameDiffEngine for /ws/screen frame.push."""

    frames_b64: tuple[str, ...]
    request_commentary: bool
    change_score: float
    captured_at: float
    trigger_reason: str


class FrameDiffEngine:
    """Tracks visual deltas locally (0 Token) and packs 1-2 frames when worth pushing."""

    def __init__(
        self,
        *,
        heartbeat_push_sec: float = 4.5,
        idle_keepalive_sec: float = 11.0,
        change_threshold: float = 0.26,
        idle_threshold: float = 0.025,
        max_edge: int = 1024,
        jpeg_quality: int = 78,
        ring_seconds: float = 10.0,
        causal_lookback_sec: float = 3.0,
    ) -> None:
        self.heartbeat_push_sec = float(heartbeat_push_sec)
        self.idle_keepalive_sec = float(idle_keepalive_sec)
        self.change_threshold = float(change_threshold)
        self.idle_threshold = float(idle_threshold)
        self.max_edge = int(max_edge)
        self.jpeg_quality = int(jpeg_quality)
        self.ring_seconds = max(3.0, float(ring_seconds))
        self.causal_lookback_sec = max(1.0, float(causal_lookback_sec))

        self._ring: deque[_RingEntry] = deque(maxlen=16)
        self._last_sample_thumb: bytes | None = None
        self._last_pushed_thumb: bytes | None = None
        self._last_push_at: float = 0.0

    def reset(self) -> None:
        """Immediately wipe all in-memory buffered frames (e.g. on privacy pause)."""
        self._ring.clear()
        self._last_sample_thumb = None
        self._last_pushed_thumb = None
        self._last_push_at = 0.0

    @property
    def ring_size(self) -> int:
        return len(self._ring)

    def _prune_ring(self, now: float) -> None:
        while self._ring and (now - self._ring[0].captured_at) > self.ring_seconds:
            self._ring.popleft()

    def _pick_before_frame(self, now: float, curr_thumb: bytes) -> _RingEntry | None:
        """Select the best pre-event frame (~causal_lookback_sec ago) that differs from now."""
        if not self._ring:
            return None
        target_ts = now - self.causal_lookback_sec
        best: _RingEntry | None = None
        best_dist = float("inf")
        for entry in self._ring:
            if (now - entry.captured_at) < 0.8:
                continue
            dist = abs(entry.captured_at - target_ts)
            if dist < best_dist:
                best_dist = dist
                best = entry
        if best is None:
            best = self._ring[0]
        if compute_change_score(best.thumb, curr_thumb) < max(self.idle_threshold, 0.03):
            return None
        return best

    def ingest(
        self,
        image: Image.Image,
        *,
        now: float | None = None,
        force_commentary: bool = False,
    ) -> FramePushDecision | None:
        """Evaluate one captured PIL image and return a push decision or None to skip."""
        ts = time.time() if now is None else float(now)
        self._prune_ring(ts)
        thumb = compute_thumbnail(image)

        step_score = (
            1.0
            if self._last_sample_thumb is None
            else compute_change_score(self._last_sample_thumb, thumb)
        )
        push_score = (
            1.0
            if self._last_pushed_thumb is None
            else compute_change_score(self._last_pushed_thumb, thumb)
        )
        effective_score = max(step_score, push_score)
        self._last_sample_thumb = thumb

        since_push = ts - self._last_push_at if self._last_push_at > 0 else float("inf")
        first_frame = self._last_push_at <= 0.0

        should_encode = (
            force_commentary
            or first_frame
            or effective_score >= self.change_threshold
            or (effective_score >= self.idle_threshold and since_push >= self.heartbeat_push_sec)
            or since_push >= self.idle_keepalive_sec
        )

        # Keep a lightweight ring snapshot ~every 2s even between pushes so dual-frame
        # causal bundles always have a recent pre-highlight reference frame.
        ring_stale = not self._ring or (ts - self._ring[-1].captured_at) >= 2.0
        if not should_encode and not ring_stale:
            return None

        curr_b64 = encode_jpeg_b64(image, max_edge=self.max_edge, quality=self.jpeg_quality)
        before_entry = (
            self._pick_before_frame(ts, thumb)
            if (force_commentary or effective_score >= self.change_threshold)
            else None
        )
        self._ring.append(_RingEntry(captured_at=ts, thumb=thumb, jpeg_b64=curr_b64))
        self._prune_ring(ts)

        if not should_encode:
            return None

        self._last_pushed_thumb = thumb
        self._last_push_at = ts

        if force_commentary:
            frames = (before_entry.jpeg_b64, curr_b64) if before_entry is not None else (curr_b64,)
            return FramePushDecision(
                frames_b64=frames,
                request_commentary=True,
                change_score=effective_score,
                captured_at=ts,
                trigger_reason="manual_look",
            )

        if first_frame:
            return FramePushDecision(
                frames_b64=(curr_b64,),
                request_commentary=False,
                change_score=1.0,
                captured_at=ts,
                trigger_reason="initial_sync",
            )

        if effective_score >= self.change_threshold:
            frames = (before_entry.jpeg_b64, curr_b64) if before_entry is not None else (curr_b64,)
            return FramePushDecision(
                frames_b64=frames,
                request_commentary=True,
                change_score=effective_score,
                captured_at=ts,
                trigger_reason="highlight_delta",
            )

        reason = "heartbeat_refresh" if effective_score >= self.idle_threshold else "idle_keepalive"
        return FramePushDecision(
            frames_b64=(curr_b64,),
            request_commentary=False,
            change_score=effective_score,
            captured_at=ts,
            trigger_reason=reason,
        )
