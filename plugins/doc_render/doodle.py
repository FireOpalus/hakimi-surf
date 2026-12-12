"""Sandboxed in-memory 2x-SSAA Pillow renderer for 「小猫随手涂鸦板」.

Security invariants:
- Strictly zero network imports and zero arbitrary filesystem opens (fonts loaded only
  from fixed ``CJK_FONT_PATHS`` via ``card_layout._load_font``).
- Enforces payload byte cap, pixel cap (including 2x supersample ceiling < ``MAX_RENDER_PIXELS``),
  primitive/vertex/text bounds BEFORE allocating any Pillow buffer.
- Checks cooperative ``deadline`` before every primitive and during encoding.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Literal

from PIL import Image, ImageDraw
from pydantic import ValidationError

from hakimi_plugin_sdk.doodle_schema import (
    DOODLE_MAX_OUTPUT_BYTES,
    DOODLE_MAX_PAYLOAD_BYTES,
    DOODLE_MAX_PIXELS,
    DOODLE_MAX_SMOOTH_SUBDIV_VERTICES,
    DOODLE_SIGNATURE_TEXT,
    ArcElement,
    DoodleSpec,
    EllipseElement,
    LineElement,
    PolygonElement,
    RectElement,
    SpeechBubbleElement,
    StampElement,
    StrokeElement,
    TextElement,
)

from .card_layout import _check_deadline, _load_font, _wrap_line
from .card_themes import CJK_FONT_PATHS, MAX_RENDER_PIXELS, CardRenderError
from .renderer import _encode_bounded_image

_SSAA = 2


class DoodleRenderError(Exception):
    """Constant-code doodle validation or rendering failure."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message or code
        super().__init__(self.code)


@dataclass(frozen=True)
class DoodlePalette:
    bg: str
    panel_bg: str
    border: str
    ink: str
    accent: str
    muted: str
    grid_line: str | None = None
    margin_line: str | None = None
    starry: bool = False


DOODLE_PALETTES: dict[str, DoodlePalette] = {
    "cream": DoodlePalette(
        bg="#fffaf0",
        panel_bg="#ffffff",
        border="#e2d1b2",
        ink="#3a2c24",
        accent="#8b55c7",
        muted="#8c7a69",
    ),
    "lavender": DoodlePalette(
        bg="#f4effc",
        panel_bg="#ffffff",
        border="#cfc0eb",
        ink="#2b2140",
        accent="#7c55c7",
        muted="#7d7299",
    ),
    "notebook": DoodlePalette(
        bg="#fbfdff",
        panel_bg="#ffffff",
        border="#cdd9ec",
        ink="#22304a",
        accent="#4b6cc9",
        muted="#7283a1",
        grid_line="#e4edf8",
        margin_line="#f4c4ce",
    ),
    "night": DoodlePalette(
        bg="#171625",
        panel_bg="#211f35",
        border="#3b345c",
        ink="#f2edff",
        accent="#b794f6",
        muted="#9b91be",
        starry=True,
    ),
    "pink": DoodlePalette(
        bg="#fff2f6",
        panel_bg="#ffffff",
        border="#f0bfd1",
        ink="#3d2233",
        accent="#dd588b",
        muted="#996d80",
    ),
}


@dataclass(frozen=True)
class RenderedDoodle:
    """Bounded rendered doodle image and metadata."""

    image_bytes: bytes
    width: int
    height: int
    format: Literal["png", "jpeg"]
    mime_type: str
    filename: str
    byte_size: int
    element_count: int
    layout: str
    theme: str

    def to_metadata(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "format": self.format,
            "byte_size": self.byte_size,
            "element_count": self.element_count,
            "layout": self.layout,
            "theme": self.theme,
        }


@dataclass(frozen=True)
class _PanelBox:
    x: float
    y: float
    w: float
    h: float

    def pt(self, nx: float, ny: float) -> tuple[float, float]:
        return (self.x + (nx / 1000.0) * self.w, self.y + (ny / 1000.0) * self.h)

    @property
    def unit(self) -> float:
        return min(self.w, self.h) / 1000.0


def _reject_json_constant(_value: str) -> Any:
    raise ValueError("non-finite JSON constant forbidden")


def _coerce_spec(raw: DoodleSpec | dict[str, Any] | str) -> DoodleSpec:
    if isinstance(raw, DoodleSpec):
        return raw
    if isinstance(raw, str):
        if not raw.strip() or len(raw.encode("utf-8")) > DOODLE_MAX_PAYLOAD_BYTES:
            raise DoodleRenderError("doodle_spec_invalid", "doodle payload empty or exceeds cap")
        try:
            parsed = json.loads(raw, parse_constant=_reject_json_constant)
        except (ValueError, TypeError, RecursionError):
            raise DoodleRenderError("doodle_spec_invalid", "malformed doodle JSON") from None
        if not isinstance(parsed, dict):
            raise DoodleRenderError("doodle_spec_invalid", "doodle payload must be a JSON object")
        try:
            return DoodleSpec.model_validate(parsed)
        except ValidationError:
            raise DoodleRenderError(
                "doodle_spec_invalid", "doodle spec validation failed"
            ) from None
    if isinstance(raw, dict):
        try:
            encoded = json.dumps(raw, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except (ValueError, TypeError):
            raise DoodleRenderError("doodle_spec_invalid", "non-serializable doodle dict") from None
        if len(encoded.encode("utf-8")) > DOODLE_MAX_PAYLOAD_BYTES:
            raise DoodleRenderError("doodle_spec_invalid", "doodle payload exceeds cap")
        try:
            return DoodleSpec.model_validate(raw)
        except ValidationError:
            raise DoodleRenderError(
                "doodle_spec_invalid", "doodle spec validation failed"
            ) from None
    raise DoodleRenderError("doodle_spec_invalid", "unsupported doodle spec type")


# ---------------------------------------------------------------------------
# Geometry helpers (Catmull-Rom smoothing, dashed strokes, rounded polylines)
# ---------------------------------------------------------------------------


def _catmull_rom_subdivide(
    pts: list[tuple[float, float]], *, max_vertices: int = DOODLE_MAX_SMOOTH_SUBDIV_VERTICES
) -> list[tuple[float, float]]:
    n = len(pts)
    if n < 3:
        return list(pts)
    segments = n - 1
    budget = max(1, (max_vertices - 1) // segments)
    steps = min(8, budget)
    if steps <= 1:
        return list(pts[:max_vertices])

    out: list[tuple[float, float]] = [pts[0]]
    for i in range(segments):
        p0 = pts[i - 1] if i > 0 else pts[i]
        p1 = pts[i]
        p2 = pts[i + 1]
        p3 = pts[i + 2] if i + 2 < n else pts[i + 1]
        for s in range(1, steps + 1):
            t = s / steps
            t2 = t * t
            t3 = t2 * t
            x = 0.5 * (
                (2.0 * p1[0])
                + (-p0[0] + p2[0]) * t
                + (2.0 * p0[0] - 5.0 * p1[0] + 4.0 * p2[0] - p3[0]) * t2
                + (-p0[0] + 3.0 * p1[0] - 3.0 * p2[0] + p3[0]) * t3
            )
            y = 0.5 * (
                (2.0 * p1[1])
                + (-p0[1] + p2[1]) * t
                + (2.0 * p0[1] - 5.0 * p1[1] + 4.0 * p2[1] - p3[1]) * t2
                + (-p0[1] + 3.0 * p1[1] - 3.0 * p2[1] + p3[1]) * t3
            )
            out.append((x, y))
            if len(out) >= max_vertices:
                return out
    return out


def _draw_cap(draw: ImageDraw.ImageDraw, pt: tuple[float, float], r: float, color: str) -> None:
    if r <= 0.7:
        return
    draw.ellipse((pt[0] - r, pt[1] - r, pt[0] + r, pt[1] + r), fill=color)


def _draw_polyline(
    draw: ImageDraw.ImageDraw,
    pts: list[tuple[float, float]],
    *,
    color: str,
    width: int,
    dashed: bool = False,
) -> None:
    if len(pts) < 2:
        return
    w = max(1, width)
    cap_r = w * 0.48
    if not dashed:
        draw.line(pts, fill=color, width=w, joint="curve")
        for pt in pts:
            _draw_cap(draw, pt, cap_r, color)
        return

    dash_len = max(8.0, w * 2.4)
    gap_len = max(6.0, w * 1.7)
    cycle = dash_len + gap_len
    acc = 0.0
    max_dashes = 512
    drawn_dashes = 0
    for idx in range(len(pts) - 1):
        x0, y0 = pts[idx]
        x1, y1 = pts[idx + 1]
        seg_len = math.hypot(x1 - x0, y1 - y0)
        if seg_len <= 1e-4:
            continue
        dx = (x1 - x0) / seg_len
        dy = (y1 - y0) / seg_len
        pos = 0.0
        while pos < seg_len - 1e-4 and drawn_dashes < max_dashes:
            phase = math.fmod(acc, cycle)
            if phase < dash_len - 1e-4:
                step = min(dash_len - phase, seg_len - pos)
                a = (x0 + dx * pos, y0 + dy * pos)
                b = (x0 + dx * (pos + step), y0 + dy * (pos + step))
                draw.line([a, b], fill=color, width=w)
                _draw_cap(draw, a, cap_r, color)
                _draw_cap(draw, b, cap_r, color)
                drawn_dashes += 1
            else:
                step = min(cycle - phase, seg_len - pos)
            advance = max(step, 1e-2)
            pos += advance
            acc = math.fmod(acc + advance, cycle)


# ---------------------------------------------------------------------------
# Background & layout
# ---------------------------------------------------------------------------


def _draw_canvas_backdrop(
    draw: ImageDraw.ImageDraw,
    width: int,
    height: int,
    palette: DoodlePalette,
    *,
    custom_bg: str | None,
) -> None:
    if custom_bg is None:
        if palette.grid_line:
            step = 32 * _SSAA
            for y in range(step, height - 16 * _SSAA, step):
                draw.line((0, y, width, y), fill=palette.grid_line, width=_SSAA)
        if palette.margin_line:
            mx = 54 * _SSAA
            draw.line((mx, 0, mx, height), fill=palette.margin_line, width=2 * _SSAA)
        if palette.starry:
            # Deterministic scattered micro-stars across the night paper.
            for idx in range(28):
                sx = ((idx * 137 + 41) % 940 + 30) / 1000.0 * width
                sy = ((idx * 251 + 73) % 920 + 40) / 1000.0 * height
                sr = (1.2 + (idx % 3) * 0.7) * _SSAA
                star_col = "#fde68a" if idx % 3 == 0 else "#c4b5fd"
                draw.ellipse((sx - sr, sy - sr, sx + sr, sy + sr), fill=star_col)


def _compute_panels(
    spec: DoodleSpec, canvas_w: int, canvas_h: int
) -> tuple[list[_PanelBox], float, float]:
    margin_x = 20.0 * _SSAA
    top_y = (54.0 if spec.title else 20.0) * _SSAA
    bot_pad = (38.0 if spec.signature else 20.0) * _SSAA
    avail_w = max(80.0, canvas_w - margin_x * 2)
    avail_h = max(80.0, canvas_h - top_y - bot_pad)

    if spec.layout == "single":
        return ([_PanelBox(margin_x, top_y, avail_w, avail_h)], top_y, bot_pad)

    if spec.layout == "grid_2x2":
        gap = 14.0 * _SSAA
        pw = (avail_w - gap) / 2.0
        ph = (avail_h - gap) / 2.0
        boxes = [
            _PanelBox(margin_x, top_y, pw, ph),
            _PanelBox(margin_x + pw + gap, top_y, pw, ph),
            _PanelBox(margin_x, top_y + ph + gap, pw, ph),
            _PanelBox(margin_x + pw + gap, top_y + ph + gap, pw, ph),
        ]
        return (boxes, top_y, bot_pad)

    # strip_4
    gap = 12.0 * _SSAA
    ph = (avail_h - gap * 3.0) / 4.0
    boxes = [_PanelBox(margin_x, top_y + idx * (ph + gap), avail_w, ph) for idx in range(4)]
    return (boxes, top_y, bot_pad)


def _draw_panel_frames(
    draw: ImageDraw.ImageDraw,
    panels: list[_PanelBox],
    palette: DoodlePalette,
) -> None:
    if len(panels) <= 1:
        return
    badge_font = _load_font(CJK_FONT_PATHS, 14 * _SSAA)
    for idx, box in enumerate(panels):
        draw.rounded_rectangle(
            (box.x, box.y, box.x + box.w, box.y + box.h),
            radius=12 * _SSAA,
            fill=palette.panel_bg,
            outline=palette.border,
            width=2 * _SSAA,
        )
        bx0 = box.x + 10 * _SSAA
        by0 = box.y + 8 * _SSAA
        br = 12 * _SSAA
        draw.ellipse((bx0, by0, bx0 + br * 2, by0 + br * 2), fill=palette.accent)
        label = str(idx + 1)
        lw = badge_font.getlength(label)
        draw.text((bx0 + br - lw / 2, by0 + 3 * _SSAA), label, font=badge_font, fill="#ffffff")


# ---------------------------------------------------------------------------
# Text & speech bubble helpers
# ---------------------------------------------------------------------------


def _wrap_multiline(
    text: str, max_width: float, font: Any, *, deadline: float | None = None
) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        lines.extend(_wrap_line(para, max(24.0, max_width), font, font, deadline=deadline))
    return lines or [""]


def _draw_speech_bubble(
    draw: ImageDraw.ImageDraw,
    elem: SpeechBubbleElement,
    box: _PanelBox,
    *,
    deadline: float | None = None,
) -> None:
    x0, y0 = box.pt(elem.x, elem.y)
    bw = (elem.w / 1000.0) * box.w
    bh = (elem.h / 1000.0) * box.h
    x1 = min(box.x + box.w, x0 + bw)
    y1 = min(box.y + box.h, y0 + bh)
    bw = max(24.0, x1 - x0)
    bh = max(24.0, y1 - y0)

    stroke_w = max(2, int(round(3.5 * _SSAA)))
    tail_len = max(14.0 * _SSAA, min(bw, bh) * 0.22)
    cx = (x0 + x1) / 2.0
    cy = (y0 + y1) / 2.0

    if elem.style == "shout":
        spikes = 18
        rx = bw * 0.52
        ry = bh * 0.52
        pts: list[tuple[float, float]] = []
        for idx in range(spikes * 2):
            ang = math.pi * idx / spikes
            scale = 1.08 if idx % 2 == 0 else 0.88
            pts.append((cx + math.cos(ang) * rx * scale, cy + math.sin(ang) * ry * scale))
        draw.polygon(pts, fill=elem.fill, outline=elem.stroke, width=stroke_w)
    else:
        radius = min(bw, bh) * (0.34 if elem.style == "thought" else 0.24)
        if elem.tail != "none":
            if elem.style == "thought":
                _draw_thought_tail(
                    draw, x0, y0, x1, y1, elem.tail, tail_len, elem.fill, elem.stroke, stroke_w
                )
            else:
                _draw_speech_tail(
                    draw, x0, y0, x1, y1, elem.tail, tail_len, elem.fill, elem.stroke, stroke_w
                )
        draw.rounded_rectangle(
            (x0, y0, x1, y1),
            radius=radius,
            fill=elem.fill,
            outline=elem.stroke,
            width=stroke_w,
        )
        # Re-paint inner join for speech tail so outline looks seamless.
        if elem.style == "speech" and elem.tail != "none":
            _mask_speech_tail_seam(draw, x0, y0, x1, y1, elem.tail, elem.fill, stroke_w)

    pad_x = max(12.0 * _SSAA, bw * 0.1)
    pad_y = max(8.0 * _SSAA, bh * 0.1)
    inner_w = max(24.0, bw - pad_x * 2)
    inner_h = max(20.0, bh - pad_y * 2)

    px_font = max(12 * _SSAA, int(round(elem.font_size * box.unit * 1.45)))
    px_font = min(px_font, 64 * _SSAA)
    font = _load_font(CJK_FONT_PATHS, px_font)
    lines = _wrap_multiline(elem.text, inner_w, font, deadline=deadline)
    line_h = int(px_font * 1.28)
    while len(lines) * line_h > inner_h and px_font > 11 * _SSAA:
        px_font = max(11 * _SSAA, int(px_font * 0.86))
        font = _load_font(CJK_FONT_PATHS, px_font)
        lines = _wrap_multiline(elem.text, inner_w, font, deadline=deadline)
        line_h = int(px_font * 1.28)

    max_lines = max(1, int(inner_h // max(1, line_h)))
    lines = lines[:max_lines]
    total_h = len(lines) * line_h
    start_y = y0 + (bh - total_h) / 2.0
    for idx, line in enumerate(lines):
        lw = font.getlength(line)
        tx = x0 + max(pad_x, (bw - lw) / 2.0)
        draw.text((tx, start_y + idx * line_h), line, font=font, fill=elem.text_color)


def _tail_triangle(
    x0: float, y0: float, x1: float, y1: float, tail: str, tail_len: float
) -> list[tuple[float, float]]:
    bw = x1 - x0
    bh = y1 - y0
    if tail == "bottom_left":
        return [(x0 + bw * 0.22, y1 - 2), (x0 + bw * 0.36, y1 - 2), (x0 + bw * 0.16, y1 + tail_len)]
    if tail == "bottom_right":
        return [(x0 + bw * 0.64, y1 - 2), (x0 + bw * 0.78, y1 - 2), (x0 + bw * 0.84, y1 + tail_len)]
    if tail == "top_left":
        return [(x0 + bw * 0.22, y0 + 2), (x0 + bw * 0.36, y0 + 2), (x0 + bw * 0.16, y0 - tail_len)]
    if tail == "top_right":
        return [(x0 + bw * 0.64, y0 + 2), (x0 + bw * 0.78, y0 + 2), (x0 + bw * 0.84, y0 - tail_len)]
    if tail == "left":
        return [(x0 + 2, y0 + bh * 0.38), (x0 + 2, y0 + bh * 0.62), (x0 - tail_len, y0 + bh * 0.56)]
    return [(x1 - 2, y0 + bh * 0.38), (x1 - 2, y0 + bh * 0.62), (x1 + tail_len, y0 + bh * 0.56)]


def _draw_speech_tail(
    draw: ImageDraw.ImageDraw,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    tail: str,
    tail_len: float,
    fill: str,
    stroke: str,
    stroke_w: int,
) -> None:
    tri = _tail_triangle(x0, y0, x1, y1, tail, tail_len)
    draw.polygon(tri, fill=fill, outline=stroke, width=stroke_w)


def _mask_speech_tail_seam(
    draw: ImageDraw.ImageDraw,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    tail: str,
    fill: str,
    stroke_w: int,
) -> None:
    bw = x1 - x0
    bh = y1 - y0
    if tail == "bottom_left":
        draw.line((x0 + bw * 0.23, y1, x0 + bw * 0.35, y1), fill=fill, width=stroke_w + 2)
    elif tail == "bottom_right":
        draw.line((x0 + bw * 0.65, y1, x0 + bw * 0.77, y1), fill=fill, width=stroke_w + 2)
    elif tail == "top_left":
        draw.line((x0 + bw * 0.23, y0, x0 + bw * 0.35, y0), fill=fill, width=stroke_w + 2)
    elif tail == "top_right":
        draw.line((x0 + bw * 0.65, y0, x0 + bw * 0.77, y0), fill=fill, width=stroke_w + 2)
    elif tail == "left":
        draw.line((x0, y0 + bh * 0.40, x0, y0 + bh * 0.60), fill=fill, width=stroke_w + 2)
    elif tail == "right":
        draw.line((x1, y0 + bh * 0.40, x1, y0 + bh * 0.60), fill=fill, width=stroke_w + 2)


def _draw_thought_tail(
    draw: ImageDraw.ImageDraw,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    tail: str,
    tail_len: float,
    fill: str,
    stroke: str,
    stroke_w: int,
) -> None:
    tri = _tail_triangle(x0, y0, x1, y1, tail, tail_len)
    sx = (tri[0][0] + tri[1][0]) / 2.0
    sy = (tri[0][1] + tri[1][1]) / 2.0
    ex, ey = tri[2]
    for frac, r_scale in ((0.42, 0.20), (0.85, 0.12)):
        px = sx + (ex - sx) * frac
        py = sy + (ey - sy) * frac
        rad = max(4.0 * _SSAA, tail_len * r_scale)
        draw.ellipse(
            (px - rad, py - rad, px + rad, py + rad), fill=fill, outline=stroke, width=stroke_w
        )


def _draw_text(
    draw: ImageDraw.ImageDraw,
    elem: TextElement,
    box: _PanelBox,
    *,
    deadline: float | None = None,
) -> None:
    x, y = box.pt(elem.x, elem.y)
    px_font = max(12 * _SSAA, min(80 * _SSAA, int(round(elem.font_size * box.unit * 1.45))))
    font = _load_font(CJK_FONT_PATHS, px_font)
    max_w = (
        (elem.max_width / 1000.0) * box.w
        if elem.max_width is not None
        else max(48.0, (box.x + box.w - x) if elem.align == "left" else box.w * 0.9)
    )
    lines = _wrap_multiline(elem.text, max_w, font, deadline=deadline)
    line_h = int(px_font * 1.28)
    for idx, line in enumerate(lines):
        lw = font.getlength(line)
        if elem.align == "center":
            lx = x - lw / 2.0
        elif elem.align == "right":
            lx = x - lw
        else:
            lx = x
        draw.text((lx, y + idx * line_h), line, font=font, fill=elem.color)


# ---------------------------------------------------------------------------
# Procedural Pillow vector stamps (zero external assets)
# ---------------------------------------------------------------------------


def _star_points(
    cx: float, cy: float, outer_r: float, inner_r: float, points: int = 5, start_deg: float = -90.0
) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for idx in range(points * 2):
        ang = math.radians(start_deg + idx * (180.0 / points))
        r = outer_r if idx % 2 == 0 else inner_r
        out.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
    return out


def _draw_cat_head_stamp(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    r: float,
    *,
    hair_color: str,
    accent_color: str,
    expression: str,
) -> None:
    outline = "#362550"
    sw = max(2, int(round(r * 0.042)))
    ear_inner = "#f9a8d4"
    skin = "#fff2e7"
    blush = "#fda4af"
    left_eye_col = "#f472b6"  # Hakimi pink-left heterochromia
    right_eye_col = "#f59e0b"  # Hakimi gold-right heterochromia

    # Back hair volume
    draw.ellipse(
        (cx - r * 1.05, cy - r * 0.85, cx + r * 1.05, cy + r * 1.02),
        fill=hair_color,
        outline=outline,
        width=sw,
    )
    # Side hair locks framing cheeks
    draw.polygon(
        [
            (cx - r * 1.02, cy - r * 0.05),
            (cx - r * 0.80, cy - r * 0.15),
            (cx - r * 0.72, cy + r * 0.96),
            (cx - r * 1.04, cy + r * 0.76),
        ],
        fill=hair_color,
        outline=outline,
        width=sw,
    )
    draw.polygon(
        [
            (cx + r * 1.02, cy - r * 0.05),
            (cx + r * 0.80, cy - r * 0.15),
            (cx + r * 0.72, cy + r * 0.96),
            (cx + r * 1.04, cy + r * 0.76),
        ],
        fill=hair_color,
        outline=outline,
        width=sw,
    )

    # Cat ears (outer purple + inner pink)
    left_ear = [
        (cx - r * 0.84, cy - r * 0.44),
        (cx - r * 0.78, cy - r * 1.18),
        (cx - r * 0.24, cy - r * 0.78),
    ]
    right_ear = [
        (cx + r * 0.84, cy - r * 0.44),
        (cx + r * 0.78, cy - r * 1.18),
        (cx + r * 0.24, cy - r * 0.78),
    ]
    draw.polygon(left_ear, fill=hair_color, outline=outline, width=sw)
    draw.polygon(right_ear, fill=hair_color, outline=outline, width=sw)
    draw.polygon(
        [
            (cx - r * 0.73, cy - r * 0.56),
            (cx - r * 0.70, cy - r * 1.00),
            (cx - r * 0.36, cy - r * 0.76),
        ],
        fill=ear_inner,
    )
    draw.polygon(
        [
            (cx + r * 0.73, cy - r * 0.56),
            (cx + r * 0.70, cy - r * 1.00),
            (cx + r * 0.36, cy - r * 0.76),
        ],
        fill=ear_inner,
    )

    # Face oval
    draw.ellipse(
        (cx - r * 0.80, cy - r * 0.56, cx + r * 0.80, cy + r * 0.88),
        fill=skin,
        outline=outline,
        width=sw,
    )

    # Bangs across forehead (layered purple triangles)
    bangs = [
        (cx - r * 0.86, cy - r * 0.36),
        (cx - r * 0.62, cy - r * 0.78),
        (cx, cy - r * 0.88),
        (cx + r * 0.62, cy - r * 0.78),
        (cx + r * 0.86, cy - r * 0.36),
        (cx + r * 0.58, cy - r * 0.10),
        (cx + r * 0.38, cy - r * 0.34),
        (cx + r * 0.14, cy - r * 0.04),
        (cx - r * 0.08, cy - r * 0.32),
        (cx - r * 0.34, cy - r * 0.05),
        (cx - r * 0.56, cy - r * 0.32),
    ]
    draw.polygon(bangs, fill=hair_color, outline=outline, width=sw)

    # Star hairpin on right temple
    draw.polygon(
        _star_points(cx + r * 0.56, cy - r * 0.42, r * 0.21, r * 0.095, points=5),
        fill=accent_color,
        outline=outline,
        width=max(2, sw - 1),
    )

    # Cheeks blush
    brx = r * (0.19 if expression == "uwu" else 0.15)
    bry = r * (0.11 if expression == "uwu" else 0.085)
    draw.ellipse(
        (cx - r * 0.52 - brx, cy + r * 0.30 - bry, cx - r * 0.52 + brx, cy + r * 0.30 + bry),
        fill=blush,
    )
    draw.ellipse(
        (cx + r * 0.52 - brx, cy + r * 0.30 - bry, cx + r * 0.52 + brx, cy + r * 0.30 + bry),
        fill=blush,
    )

    # Eyes (heterochromia pink-left / gold-right)
    ey = cy + r * 0.12
    ex_off = r * 0.34
    erx = r * 0.15
    ery = r * 0.18

    if expression == "sleepy":
        for sx in (-1, 1):
            ex = cx + sx * ex_off
            draw.arc(
                (ex - erx, ey - ery * 0.45, ex + erx, ey + ery * 0.65),
                start=15,
                end=165,
                fill=outline,
                width=max(3, sw + 1),
            )
    elif expression == "uwu":
        for sx in (-1, 1):
            ex = cx + sx * ex_off
            draw.arc(
                (ex - erx, ey - ery * 0.55, ex + erx, ey + ery * 0.75),
                start=195,
                end=345,
                fill=outline,
                width=max(3, sw + 1),
            )
    elif expression == "shock":
        for sx, iris in ((-1, left_eye_col), (1, right_eye_col)):
            ex = cx + sx * ex_off
            draw.ellipse(
                (ex - erx * 1.15, ey - ery * 1.1, ex + erx * 1.15, ey + ery * 1.1),
                fill="#ffffff",
                outline=outline,
                width=sw,
            )
            pr = r * 0.065
            draw.ellipse(
                (ex - pr, ey - pr, ex + pr, ey + pr),
                fill=iris,
                outline=outline,
                width=max(1, sw // 2),
            )
    else:
        for sx, iris in ((-1, left_eye_col), (1, right_eye_col)):
            ex = cx + sx * ex_off
            draw.ellipse(
                (ex - erx, ey - ery, ex + erx, ey + ery), fill=iris, outline=outline, width=sw
            )
            # Pupil
            draw.ellipse(
                (ex - erx * 0.48, ey - ery * 0.38, ex + erx * 0.48, ey + ery * 0.52),
                fill=outline,
            )
            # Specular highlights
            hr = r * 0.055
            draw.ellipse(
                (
                    ex - erx * 0.45 - hr,
                    ey - ery * 0.42 - hr,
                    ex - erx * 0.45 + hr,
                    ey - ery * 0.42 + hr,
                ),
                fill="#ffffff",
            )
            hr2 = r * 0.03
            draw.ellipse(
                (
                    ex + erx * 0.30 - hr2,
                    ey + ery * 0.32 - hr2,
                    ex + erx * 0.30 + hr2,
                    ey + ery * 0.32 + hr2,
                ),
                fill="#ffffff",
            )
            if expression == "smug":
                # Half-lidded top cover
                draw.rectangle(
                    (ex - erx * 1.1, ey - ery * 1.1, ex + erx * 1.1, ey - ery * 0.15), fill=skin
                )
                draw.line(
                    (ex - erx * 1.05, ey - ery * 0.15, ex + erx * 1.05, ey - ery * 0.15),
                    fill=outline,
                    width=max(3, sw),
                )
            elif expression == "cry":
                tear_col = "#38bdf8"
                draw.ellipse(
                    (ex - erx * 0.4, ey + ery * 0.72, ex + erx * 0.4, ey + ery * 1.38),
                    fill=tear_col,
                )
            elif expression == "angry":
                if sx < 0:
                    draw.line(
                        (ex - erx, ey - ery * 1.25, ex + erx, ey - ery * 0.78),
                        fill=outline,
                        width=max(3, sw + 1),
                    )
                else:
                    draw.line(
                        (ex - erx, ey - ery * 0.78, ex + erx, ey - ery * 1.25),
                        fill=outline,
                        width=max(3, sw + 1),
                    )

    # Mouth
    my = cy + r * 0.46
    mw = max(3, sw)
    if expression in {"happy", "uwu"}:
        # Classic ":3" cat mouth
        draw.arc(
            (cx - r * 0.18, my - r * 0.10, cx, my + r * 0.12),
            start=0,
            end=180,
            fill=outline,
            width=mw,
        )
        draw.arc(
            (cx, my - r * 0.10, cx + r * 0.18, my + r * 0.12),
            start=0,
            end=180,
            fill=outline,
            width=mw,
        )
    elif expression == "smug":
        draw.arc(
            (cx - r * 0.18, my - r * 0.08, cx + r * 0.22, my + r * 0.14),
            start=10,
            end=150,
            fill=outline,
            width=mw,
        )
    elif expression == "shock":
        draw.ellipse(
            (cx - r * 0.11, my - r * 0.10, cx + r * 0.11, my + r * 0.16),
            fill="#fb7185",
            outline=outline,
            width=mw,
        )
    elif expression == "cry":
        draw.arc(
            (cx - r * 0.16, my, cx + r * 0.16, my + r * 0.20),
            start=195,
            end=345,
            fill=outline,
            width=mw,
        )
    elif expression == "sleepy":
        draw.ellipse(
            (cx - r * 0.06, my - r * 0.05, cx + r * 0.06, my + r * 0.09),
            fill="#f9a8d4",
            outline=outline,
            width=max(2, mw - 1),
        )
    elif expression == "angry":
        draw.polygon(
            [
                (cx - r * 0.16, my + r * 0.04),
                (cx + r * 0.16, my + r * 0.04),
                (cx + r * 0.10, my + r * 0.16),
                (cx - r * 0.10, my + r * 0.16),
            ],
            fill="#fb7185",
            outline=outline,
            width=mw,
        )
        # Cute tiny fang
        draw.polygon(
            [
                (cx + r * 0.04, my + r * 0.04),
                (cx + r * 0.12, my + r * 0.04),
                (cx + r * 0.08, my + r * 0.13),
            ],
            fill="#ffffff",
        )


def _draw_stamp(draw: ImageDraw.ImageDraw, elem: StampElement, box: _PanelBox) -> None:
    cx, cy = box.pt(elem.cx, elem.cy)
    r = (elem.size * box.unit) * 0.5
    kind = elem.kind
    outline = "#362550"
    sw = max(2, int(round(r * 0.08)))

    if kind == "cat_head":
        _draw_cat_head_stamp(
            draw,
            cx,
            cy,
            r,
            hair_color=elem.color or "#8b5cf6",
            accent_color=elem.accent_color or "#fbbf24",
            expression=elem.expression,
        )
        return

    if kind == "cat_ears":
        col = elem.color or "#8b5cf6"
        inner = elem.accent_color or "#f9a8d4"
        for sx in (-1, 1):
            outer_pts = [
                (cx + sx * r * 0.95, cy + r * 0.45),
                (cx + sx * r * 0.72, cy - r * 0.78),
                (cx + sx * r * 0.15, cy + r * 0.25),
            ]
            inner_pts = [
                (cx + sx * r * 0.80, cy + r * 0.34),
                (cx + sx * r * 0.66, cy - r * 0.48),
                (cx + sx * r * 0.30, cy + r * 0.20),
            ]
            draw.polygon(outer_pts, fill=col, outline=outline, width=sw)
            draw.polygon(inner_pts, fill=inner)
        return

    if kind == "paw":
        col = elem.color or "#f472b6"
        pad = elem.accent_color or "#fbcfe8"
        draw.ellipse(
            (cx - r * 0.52, cy - r * 0.12, cx + r * 0.52, cy + r * 0.72),
            fill=col,
            outline=outline,
            width=sw,
        )
        draw.ellipse((cx - r * 0.32, cy + r * 0.06, cx + r * 0.32, cy + r * 0.54), fill=pad)
        toes = [(-0.58, -0.20), (-0.22, -0.52), (0.22, -0.52), (0.58, -0.20)]
        for tx, ty in toes:
            tr = r * 0.22
            draw.ellipse(
                (cx + tx * r - tr, cy + ty * r - tr, cx + tx * r + tr, cy + ty * r + tr),
                fill=col,
                outline=outline,
                width=max(2, sw - 1),
            )
        return

    if kind == "star":
        col = elem.color or "#fbbf24"
        draw.polygon(
            _star_points(cx, cy, r * 0.95, r * 0.42, points=5), fill=col, outline=outline, width=sw
        )
        return

    if kind == "sparkle":
        col = elem.color or "#f59e0b"
        draw.polygon(
            _star_points(cx, cy, r * 0.92, r * 0.26, points=4, start_deg=0.0),
            fill=col,
            outline=outline,
            width=max(2, sw - 1),
        )
        draw.polygon(
            _star_points(cx + r * 0.62, cy - r * 0.56, r * 0.34, r * 0.10, points=4, start_deg=0.0),
            fill=elem.accent_color or "#a855f7",
        )
        return

    if kind == "heart":
        col = elem.color or "#fb7185"
        pts: list[tuple[float, float]] = []
        for idx in range(36):
            t = 2.0 * math.pi * idx / 36.0
            hx = 16.0 * (math.sin(t) ** 3)
            hy = -(
                13.0 * math.cos(t) - 5.0 * math.cos(2 * t) - 2.0 * math.cos(3 * t) - math.cos(4 * t)
            )
            pts.append((cx + hx * (r / 17.5), cy + hy * (r / 17.5)))
        draw.polygon(pts, fill=col, outline=outline, width=sw)
        return

    if kind == "sweat":
        col = elem.color or "#38bdf8"
        pts = [(cx, cy - r * 0.92)]
        for idx in range(19):
            ang = math.radians(-10.0 + idx * (200.0 / 18.0))
            pts.append((cx + math.cos(ang) * r * 0.56, cy + r * 0.24 + math.sin(ang) * r * 0.56))
        draw.polygon(pts, fill=col, outline=outline, width=sw)
        draw.ellipse((cx - r * 0.24, cy + r * 0.05, cx - r * 0.06, cy + r * 0.35), fill="#ffffff")
        return

    if kind == "anger":
        col = elem.color or "#ef4444"
        w = max(3, int(round(r * 0.18)))
        o = r * 0.22
        l_ext = r * 0.85
        for sx, sy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
            draw.line(
                [
                    (cx + sx * l_ext, cy + sy * o),
                    (cx + sx * o, cy + sy * o),
                    (cx + sx * o, cy + sy * l_ext),
                ],
                fill=col,
                width=w,
                joint="curve",
            )
        return

    if kind == "music_note":
        col = elem.color or "#a855f7"
        w = max(3, int(round(r * 0.14)))
        draw.ellipse(
            (cx - r * 0.65, cy + r * 0.25, cx - r * 0.10, cy + r * 0.68),
            fill=col,
            outline=outline,
            width=max(2, sw - 1),
        )
        draw.ellipse(
            (cx + r * 0.12, cy + r * 0.10, cx + r * 0.67, cy + r * 0.53),
            fill=col,
            outline=outline,
            width=max(2, sw - 1),
        )
        draw.line((cx - r * 0.14, cy + r * 0.42, cx - r * 0.14, cy - r * 0.62), fill=col, width=w)
        draw.line((cx + r * 0.62, cy + r * 0.28, cx + r * 0.62, cy - r * 0.74), fill=col, width=w)
        draw.polygon(
            [
                (cx - r * 0.18, cy - r * 0.62),
                (cx + r * 0.66, cy - r * 0.78),
                (cx + r * 0.66, cy - r * 0.54),
                (cx - r * 0.18, cy - r * 0.38),
            ],
            fill=col,
        )
        return

    if kind == "fish":
        col = elem.color or "#60a5fa"
        draw.polygon(
            [(cx + r * 0.40, cy), (cx + r * 0.96, cy - r * 0.46), (cx + r * 0.96, cy + r * 0.46)],
            fill=col,
            outline=outline,
            width=sw,
        )
        draw.ellipse(
            (cx - r * 0.88, cy - r * 0.46, cx + r * 0.54, cy + r * 0.46),
            fill=col,
            outline=outline,
            width=sw,
        )
        draw.ellipse(
            (cx - r * 0.56, cy - r * 0.16, cx - r * 0.38, cy + r * 0.02),
            fill="#ffffff",
            outline=outline,
            width=max(1, sw // 2),
        )
        draw.arc(
            (cx - r * 0.20, cy - r * 0.22, cx + r * 0.16, cy + r * 0.22),
            start=220,
            end=330,
            fill=outline,
            width=max(2, sw - 1),
        )
        return

    if kind == "zzz":
        col = elem.color or "#a78bfa"
        w = max(3, int(round(r * 0.13)))
        for idx, (ox, oy, sz) in enumerate(
            ((-0.46, 0.36, 0.24), (0.0, 0.0, 0.32), (0.48, -0.44, 0.40))
        ):
            zx, zy = cx + ox * r, cy + oy * r
            s = sz * r
            draw.line(
                [(zx - s, zy - s), (zx + s, zy - s), (zx - s, zy + s), (zx + s, zy + s)],
                fill=col,
                width=max(2, w - (2 - idx)),
            )
        return

    if kind == "question":
        col = elem.color or "#3b82f6"
        w = max(4, int(round(r * 0.20)))
        draw.arc(
            (cx - r * 0.42, cy - r * 0.86, cx + r * 0.42, cy - r * 0.04),
            start=190,
            end=75,
            fill=col,
            width=w,
        )
        draw.line((cx + r * 0.08, cy - r * 0.08, cx, cy + r * 0.34), fill=col, width=w)
        dr = r * 0.13
        draw.ellipse((cx - dr, cy + r * 0.62 - dr, cx + dr, cy + r * 0.62 + dr), fill=col)
        return

    if kind == "exclaim":
        col = elem.color or "#ef4444"
        draw.rounded_rectangle(
            (cx - r * 0.16, cy - r * 0.88, cx + r * 0.16, cy + r * 0.32),
            radius=r * 0.12,
            fill=col,
            outline=outline,
            width=max(2, sw - 1),
        )
        dr = r * 0.16
        draw.ellipse(
            (cx - dr, cy + r * 0.66 - dr, cx + dr, cy + r * 0.66 + dr),
            fill=col,
            outline=outline,
            width=max(2, sw - 1),
        )
        return

    if kind == "blush":
        col = elem.color or "#fda4af"
        stroke_col = elem.accent_color or "#f43f5e"
        draw.ellipse((cx - r * 0.90, cy - r * 0.48, cx + r * 0.90, cy + r * 0.48), fill=col)
        w = max(2, int(round(r * 0.11)))
        for ox in (-0.36, 0.0, 0.36):
            draw.line(
                (cx + (ox - 0.14) * r, cy + r * 0.22, cx + (ox + 0.14) * r, cy - r * 0.22),
                fill=stroke_col,
                width=w,
            )
        return

    if kind == "crown":
        col = elem.color or "#fbbf24"
        gem = elem.accent_color or "#f43f5e"
        pts = [
            (cx - r * 0.84, cy + r * 0.56),
            (cx - r * 0.92, cy - r * 0.42),
            (cx - r * 0.38, cy + r * 0.06),
            (cx, cy - r * 0.68),
            (cx + r * 0.38, cy + r * 0.06),
            (cx + r * 0.92, cy - r * 0.42),
            (cx + r * 0.84, cy + r * 0.56),
        ]
        draw.polygon(pts, fill=col, outline=outline, width=sw)
        for gx in (-0.42, 0.0, 0.42):
            gr = r * 0.11
            draw.ellipse(
                (cx + gx * r - gr, cy + r * 0.28 - gr, cx + gx * r + gr, cy + r * 0.28 + gr),
                fill=gem,
            )


# ---------------------------------------------------------------------------
# Element dispatcher & main entrypoint
# ---------------------------------------------------------------------------


def _draw_element(
    draw: ImageDraw.ImageDraw,
    elem: Any,
    panels: list[_PanelBox],
    *,
    deadline: float | None = None,
) -> None:
    panel_idx = elem.panel if (elem.panel is not None and elem.panel < len(panels)) else 0
    box = panels[panel_idx]
    unit = box.unit

    if isinstance(elem, StrokeElement):
        raw_pts = [box.pt(p[0], p[1]) for p in elem.points]
        pts = (
            _catmull_rom_subdivide(raw_pts, max_vertices=DOODLE_MAX_SMOOTH_SUBDIV_VERTICES)
            if elem.smooth
            else raw_pts
        )
        width_px = max(2, int(round(elem.width * unit * 1.6)))
        _draw_polyline(draw, pts, color=elem.color, width=width_px, dashed=elem.dashed)
        return

    if isinstance(elem, LineElement):
        p1 = box.pt(elem.x1, elem.y1)
        p2 = box.pt(elem.x2, elem.y2)
        width_px = max(2, int(round(elem.width * unit * 1.6)))
        _draw_polyline(draw, [p1, p2], color=elem.color, width=width_px, dashed=False)
        if elem.arrow:
            ang = math.atan2(p2[1] - p1[1], p2[0] - p1[0])
            head = max(14.0 * _SSAA, width_px * 3.2)
            spread = 0.48
            a1 = (p2[0] - head * math.cos(ang - spread), p2[1] - head * math.sin(ang - spread))
            a2 = (p2[0] - head * math.cos(ang + spread), p2[1] - head * math.sin(ang + spread))
            draw.polygon([p2, a1, a2], fill=elem.color)
        return

    if isinstance(elem, RectElement):
        x0, y0 = box.pt(elem.x, elem.y)
        x1 = x0 + (elem.w / 1000.0) * box.w
        y1 = y0 + (elem.h / 1000.0) * box.h
        sw = max(0, int(round(elem.stroke_width * unit * 1.6))) if elem.stroke else 0
        outline = elem.stroke if sw > 0 else None
        if elem.radius > 0:
            rad = min(elem.radius * unit, (x1 - x0) / 2.0, (y1 - y0) / 2.0)
            draw.rounded_rectangle(
                (x0, y0, x1, y1), radius=rad, fill=elem.fill, outline=outline, width=sw
            )
        else:
            draw.rectangle((x0, y0, x1, y1), fill=elem.fill, outline=outline, width=sw)
        return

    if isinstance(elem, EllipseElement):
        cx, cy = box.pt(elem.cx, elem.cy)
        rx = (elem.rx / 1000.0) * box.w
        ry = (elem.ry / 1000.0) * box.h
        sw = max(0, int(round(elem.stroke_width * unit * 1.6))) if elem.stroke else 0
        outline = elem.stroke if sw > 0 else None
        draw.ellipse(
            (cx - rx, cy - ry, cx + rx, cy + ry), fill=elem.fill, outline=outline, width=sw
        )
        return

    if isinstance(elem, PolygonElement):
        pts = [box.pt(p[0], p[1]) for p in elem.points]
        sw = max(0, int(round(elem.stroke_width * unit * 1.6))) if elem.stroke else 0
        outline = elem.stroke if sw > 0 else None
        draw.polygon(pts, fill=elem.fill, outline=outline, width=sw)
        return

    if isinstance(elem, ArcElement):
        cx, cy = box.pt(elem.cx, elem.cy)
        rx = (elem.rx / 1000.0) * box.w
        ry = (elem.ry / 1000.0) * box.h
        w = max(2, int(round(elem.width * unit * 1.6)))
        draw.arc(
            (cx - rx, cy - ry, cx + rx, cy + ry),
            start=elem.start_deg,
            end=elem.end_deg,
            fill=elem.color,
            width=w,
        )
        return

    if isinstance(elem, SpeechBubbleElement):
        _draw_speech_bubble(draw, elem, box, deadline=deadline)
        return

    if isinstance(elem, TextElement):
        _draw_text(draw, elem, box, deadline=deadline)
        return

    if isinstance(elem, StampElement):
        _draw_stamp(draw, elem, box)


def render_doodle_bytes(
    raw_spec: DoodleSpec | dict[str, Any] | str,
    *,
    max_bytes: int = DOODLE_MAX_OUTPUT_BYTES,
    deadline: float | None = None,
) -> RenderedDoodle:
    """Render a strictly bounded ``DoodleSpec`` to PNG or JPEG bytes using 2x SSAA."""
    _check_deadline(deadline)
    spec = _coerce_spec(raw_spec)

    if spec.width * spec.height > DOODLE_MAX_PIXELS:
        raise DoodleRenderError("doodle_too_large", "canvas dimensions exceed pixel limit")
    ss_w = spec.width * _SSAA
    ss_h = spec.height * _SSAA
    if ss_w * ss_h > MAX_RENDER_PIXELS:
        raise DoodleRenderError("doodle_too_large", "supersampled canvas exceeds MAX_RENDER_PIXELS")

    palette = DOODLE_PALETTES[spec.theme]
    bg_color = spec.background or palette.bg
    byte_cap = min(max(4096, int(max_bytes)), DOODLE_MAX_OUTPUT_BYTES)

    try:
        _check_deadline(deadline)
        hi_img = Image.new("RGB", (ss_w, ss_h), bg_color)
        draw = ImageDraw.Draw(hi_img)
        _draw_canvas_backdrop(draw, ss_w, ss_h, palette, custom_bg=spec.background)

        panels, _top_y, _bot_pad = _compute_panels(spec, ss_w, ss_h)
        _draw_panel_frames(draw, panels, palette)

        if spec.title:
            title_font = _load_font(CJK_FONT_PATHS, 22 * _SSAA)
            tw = title_font.getlength(spec.title)
            draw.text(
                (max(20.0 * _SSAA, (ss_w - tw) / 2.0), 14.0 * _SSAA),
                spec.title,
                font=title_font,
                fill=palette.accent,
            )

        for elem in spec.elements:
            _check_deadline(deadline)
            _draw_element(draw, elem, panels, deadline=deadline)

        if spec.signature:
            sig_font = _load_font(CJK_FONT_PATHS, 14 * _SSAA)
            sw_len = sig_font.getlength(DOODLE_SIGNATURE_TEXT)
            draw.text(
                (max(18.0 * _SSAA, ss_w - sw_len - 22.0 * _SSAA), ss_h - 28.0 * _SSAA),
                DOODLE_SIGNATURE_TEXT,
                font=sig_font,
                fill=palette.muted,
            )

        _check_deadline(deadline)
        final_img = hi_img.resize((spec.width, spec.height), Image.Resampling.LANCZOS)
        raw = _encode_bounded_image(final_img, spec.format, byte_cap, deadline=deadline)
    except TimeoutError:
        raise
    except DoodleRenderError:
        raise
    except CardRenderError as exc:
        code = "doodle_too_large" if exc.code == "card_too_large" else "render_failed"
        raise DoodleRenderError(code, exc.message) from None
    except Exception:
        raise DoodleRenderError("render_failed", "doodle rendering failed") from None

    mime_type = "image/png" if spec.format == "png" else "image/jpeg"
    filename = "doodle.png" if spec.format == "png" else "doodle.jpg"
    return RenderedDoodle(
        image_bytes=raw,
        width=spec.width,
        height=spec.height,
        format=spec.format,
        mime_type=mime_type,
        filename=filename,
        byte_size=len(raw),
        element_count=len(spec.elements),
        layout=spec.layout,
        theme=spec.theme,
    )


__all__ = [
    "DOODLE_PALETTES",
    "DoodlePalette",
    "DoodleRenderError",
    "RenderedDoodle",
    "render_doodle_bytes",
]
