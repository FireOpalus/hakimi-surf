"""Sandboxed in-memory Pillow Markdown/code/table card renderer.

Security invariants:
- Strictly enforces Pillow ``Image.MAX_IMAGE_PIXELS`` and explicit canvas pixel ceiling.
- Validates text length, dimensions, format, and theme before allocating any image buffer.
- Zero network I/O and zero user-controlled filesystem paths (reads only fixed system font paths).
"""

from __future__ import annotations

import io
from typing import Literal

from PIL import Image, ImageDraw

from .card_blocks import CardFonts, CardRenderContext, DrawOp, layout_block
from .card_layout import (
    FENCE_END_RE,
    FENCE_START_RE,
    TABLE_SEP_RE,
    _check_deadline,
    _draw_mixed,
    _draw_rich_lines,
    _fit_prefix_end,
    _load_font,
    _mixed_width,
    _parse_blocks,
    _split_runs,
    _split_table_row,
    _tokenize_inline,
    _wrap_line,
    _wrap_rich_lines,
)
from .card_themes import (
    CARD_THEMES,
    CARD_WIDTH,
    CJK_FONT_PATHS,
    HARD_MAX_CARD_HEIGHT,
    MAX_CARD_BYTES,
    MAX_CARD_HEIGHT,
    MAX_CARD_WIDTH,
    MAX_INPUT_CHARS,
    MAX_RENDER_PIXELS,
    MIN_CARD_HEIGHT,
    MIN_CARD_WIDTH,
    MONO_FONT_PATHS,
    CardPalette,
    CardRenderError,
    RenderedCard,
    apply_pillow_pixel_limit,
)


def _validate_render_params(
    text: str,
    *,
    fmt: str,
    width: int,
    max_height: int,
    theme: str,
    max_bytes: int,
) -> tuple[Literal["png", "jpeg"], CardPalette, int]:
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_INPUT_CHARS:
        raise CardRenderError("card_text_invalid")
    norm_fmt = str(fmt or "png").strip().lower()
    if norm_fmt not in {"png", "jpeg"}:
        raise CardRenderError("card_text_invalid")
    if isinstance(width, bool) or not isinstance(width, int):
        raise CardRenderError("card_text_invalid")
    if not (MIN_CARD_WIDTH <= width <= MAX_CARD_WIDTH):
        raise CardRenderError("card_text_invalid")
    if isinstance(max_height, bool) or not isinstance(max_height, int):
        raise CardRenderError("card_text_invalid")
    if not (MIN_CARD_HEIGHT <= max_height <= HARD_MAX_CARD_HEIGHT):
        raise CardRenderError("card_text_invalid")
    if width * max_height > MAX_RENDER_PIXELS:
        raise CardRenderError("card_too_large")
    palette = CARD_THEMES.get(str(theme or "lavender").strip().lower())
    if palette is None:
        raise CardRenderError("card_text_invalid")
    byte_cap = min(max(4096, int(max_bytes)), MAX_CARD_BYTES)
    typed_fmt: Literal["png", "jpeg"] = "png" if norm_fmt == "png" else "jpeg"
    return typed_fmt, palette, byte_cap


def render_card_bytes(
    text: str,
    *,
    fmt: str = "png",
    width: int = CARD_WIDTH,
    max_height: int = MAX_CARD_HEIGHT,
    theme: str = "lavender",
    max_bytes: int = MAX_CARD_BYTES,
    deadline: float | None = None,
) -> RenderedCard:
    """Render plain text or Markdown card to bounded PNG or JPEG bytes."""
    _check_deadline(deadline)
    typed_fmt, palette, byte_cap = _validate_render_params(
        text,
        fmt=fmt,
        width=width,
        max_height=max_height,
        theme=theme,
        max_bytes=max_bytes,
    )

    try:
        fonts = CardFonts.load_default()
        outer_pad = 24 if width >= 520 else 14
        content_x = 56 if width >= 520 else 28
        content_w = max(160, width - content_x * 2)
        ctx = CardRenderContext(
            content_x=content_x,
            content_w=content_w,
            palette=palette,
            fonts=fonts,
            deadline=deadline,
        )

        ops: list[tuple[int, DrawOp]] = []
        y = 92
        truncated = False
        for block in _parse_blocks(text):
            _check_deadline(deadline)
            h_need, fn = layout_block(ctx, block)
            if y + h_need > max_height - 84:
                truncated = True
                break
            ops.append((y, fn))
            y += h_need

        footer_note_h = 34 if truncated else 0
        canvas_h = min(max_height, max(180, y + footer_note_h + 52))
        if width * canvas_h > MAX_RENDER_PIXELS:
            raise CardRenderError("card_too_large")

        _check_deadline(deadline)
        image = Image.new("RGB", (width, canvas_h), palette.outer_bg)
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle(
            (outer_pad, outer_pad, width - outer_pad, canvas_h - outer_pad),
            radius=16,
            fill=palette.card_bg,
            outline=palette.card_border,
            width=1,
        )
        draw.text((content_x, 44), "吉米奈喵 · 排版卡片", font=fonts.small, fill=palette.accent)
        draw.line((content_x, 76, width - content_x, 76), fill=palette.divider, width=1)
        for top, fn in ops:
            _check_deadline(deadline)
            fn(draw, top)
        if truncated:
            draw.text(
                (content_x, canvas_h - 64),
                "…… 内容较长，超出部分已折叠 ……",
                font=fonts.small,
                fill=palette.muted,
            )

        raw = _encode_bounded_image(image, typed_fmt, byte_cap, deadline=deadline)
    except (CardRenderError, TimeoutError):
        raise
    except Exception:
        raise CardRenderError("render_failed") from None

    mime_type = "image/png" if typed_fmt == "png" else "image/jpeg"
    filename = "card.png" if typed_fmt == "png" else "card.jpg"
    return RenderedCard(
        image_bytes=raw,
        width=width,
        height=canvas_h,
        format=typed_fmt,
        mime_type=mime_type,
        filename=filename,
        byte_size=len(raw),
        truncated=truncated,
    )


def _encode_bounded_image(
    image: Image.Image,
    fmt: str,
    byte_cap: int,
    *,
    deadline: float | None = None,
) -> bytes:
    if fmt == "png":
        for compress_level in (6, 9):
            _check_deadline(deadline)
            target = io.BytesIO()
            image.save(target, format="PNG", optimize=True, compress_level=compress_level)
            raw = target.getvalue()
            if len(raw) <= byte_cap:
                return raw
        _check_deadline(deadline)
        quantized = image.quantize(colors=256)
        target = io.BytesIO()
        quantized.save(target, format="PNG", optimize=True, compress_level=9)
        raw = target.getvalue()
        if len(raw) <= byte_cap:
            return raw
        raise CardRenderError("card_too_large")

    for quality in (88, 80, 72):
        _check_deadline(deadline)
        target = io.BytesIO()
        image.save(target, format="JPEG", quality=quality, optimize=True)
        raw = target.getvalue()
        if len(raw) <= byte_cap:
            return raw
    raise CardRenderError("card_too_large")


__all__ = [
    "CARD_THEMES",
    "CARD_WIDTH",
    "CJK_FONT_PATHS",
    "FENCE_END_RE",
    "FENCE_START_RE",
    "HARD_MAX_CARD_HEIGHT",
    "MAX_CARD_BYTES",
    "MAX_CARD_HEIGHT",
    "MAX_CARD_WIDTH",
    "MAX_INPUT_CHARS",
    "MAX_RENDER_PIXELS",
    "MIN_CARD_HEIGHT",
    "MIN_CARD_WIDTH",
    "MONO_FONT_PATHS",
    "TABLE_SEP_RE",
    "CardPalette",
    "CardRenderError",
    "RenderedCard",
    "_check_deadline",
    "_draw_mixed",
    "_draw_rich_lines",
    "_encode_bounded_image",
    "_fit_prefix_end",
    "_load_font",
    "_mixed_width",
    "_parse_blocks",
    "_split_runs",
    "_split_table_row",
    "_tokenize_inline",
    "_wrap_line",
    "_wrap_rich_lines",
    "apply_pillow_pixel_limit",
    "render_card_bytes",
]
