"""Per-block layout and Pillow draw operation builders for Markdown cards."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .card_layout import (
    _check_deadline,
    _draw_mixed,
    _draw_rich_lines,
    _load_font,
    _wrap_line,
    _wrap_rich_lines,
)
from .card_themes import CJK_FONT_PATHS, MONO_FONT_PATHS, CardPalette

DrawOp = Callable[[Any, int], None]


@dataclass(frozen=True)
class CardFonts:
    body: Any
    small: Any
    h1: Any
    h2: Any
    h3: Any
    code_ascii: Any
    code_cjk: Any
    inline_ascii: Any
    inline_cjk: Any

    @classmethod
    def load_default(cls) -> CardFonts:
        return cls(
            body=_load_font(CJK_FONT_PATHS, 22),
            small=_load_font(CJK_FONT_PATHS, 17),
            h1=_load_font(CJK_FONT_PATHS, 29),
            h2=_load_font(CJK_FONT_PATHS, 25),
            h3=_load_font(CJK_FONT_PATHS, 23),
            code_ascii=_load_font(MONO_FONT_PATHS, 19),
            code_cjk=_load_font(CJK_FONT_PATHS, 19),
            inline_ascii=_load_font(MONO_FONT_PATHS, 20),
            inline_cjk=_load_font(CJK_FONT_PATHS, 20),
        )


@dataclass(frozen=True)
class CardRenderContext:
    content_x: int
    content_w: int
    palette: CardPalette
    fonts: CardFonts
    deadline: float | None = None


def layout_heading_block(
    ctx: CardRenderContext, level: int, heading_text: str
) -> tuple[int, DrawOp]:
    fonts = ctx.fonts
    h_font = fonts.h1 if level == 1 else fonts.h2 if level == 2 else fonts.h3
    line_h = 38 if level == 1 else 34
    wrapped = _wrap_line(
        heading_text,
        max(80.0, ctx.content_w - 18),
        h_font,
        h_font,
        deadline=ctx.deadline,
    )
    total_h = len(wrapped) * line_h + 14

    def _draw(d: Any, top: int) -> None:
        d.rounded_rectangle(
            (ctx.content_x, top + 4, ctx.content_x + 5, top + total_h - 14),
            radius=3,
            fill=ctx.palette.accent,
        )
        for idx, line in enumerate(wrapped):
            d.text(
                (ctx.content_x + 16, top + idx * line_h),
                line,
                font=h_font,
                fill=ctx.palette.heading,
            )

    return total_h, _draw


def layout_code_block(
    ctx: CardRenderContext, lang: str, raw_lines: list[str]
) -> tuple[int, DrawOp]:
    fonts = ctx.fonts
    inner_w = max(80.0, ctx.content_w - 36)
    wrapped_code: list[str] = []
    for raw_line in raw_lines:
        _check_deadline(ctx.deadline)
        wrapped_code.extend(
            _wrap_line(
                raw_line,
                inner_w,
                fonts.code_ascii,
                fonts.code_cjk,
                deadline=ctx.deadline,
            )
        )
    wrapped_code = wrapped_code[:120]
    line_h = 28
    header_h = 36
    box_h = header_h + 16 + len(wrapped_code) * line_h + 14

    def _draw(d: Any, top: int) -> None:
        d.rounded_rectangle(
            (ctx.content_x, top, ctx.content_x + ctx.content_w, top + box_h - 12),
            radius=12,
            fill=ctx.palette.code_bg,
            outline=ctx.palette.code_border,
            width=1,
        )
        d.rounded_rectangle(
            (ctx.content_x + 1, top + 1, ctx.content_x + ctx.content_w - 1, top + header_h),
            radius=11,
            fill=ctx.palette.code_header_bg,
        )
        for dot_i, color in enumerate(("#e06c75", "#e5c07b", "#98c379")):
            cx = ctx.content_x + 18 + dot_i * 18
            cy = top + 18
            d.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), fill=color)
        d.text(
            (ctx.content_x + 76, top + 9),
            lang,
            font=fonts.small,
            fill=ctx.palette.code_lang,
        )
        text_y = top + header_h + 12
        for idx, cline in enumerate(wrapped_code):
            _draw_mixed(
                d,
                (ctx.content_x + 18, text_y + idx * line_h),
                cline,
                fonts.code_ascii,
                fonts.code_cjk,
                ctx.palette.code_text,
            )

    return box_h, _draw


def layout_table_block(ctx: CardRenderContext, rows: list[list[str]]) -> tuple[int, DrawOp]:
    fonts = ctx.fonts
    ncols = len(rows[0])
    raw_widths = [0.0] * ncols
    for r in rows[:20]:
        for col_i, cell in enumerate(r):
            raw_widths[col_i] = max(raw_widths[col_i], fonts.small.getlength(cell) + 22, 64.0)
    total_raw = sum(raw_widths) or 1.0
    col_widths = [max(56.0, ctx.content_w * (w / total_raw)) for w in raw_widths]
    scale = ctx.content_w / sum(col_widths)
    col_widths = [w * scale for w in col_widths]

    row_layouts: list[tuple[list[list[str]], int]] = []
    cell_line_h = 24
    for r in rows:
        _check_deadline(ctx.deadline)
        cell_wrapped = [
            _wrap_line(
                cell,
                max(36.0, col_widths[ci] - 18),
                fonts.small,
                fonts.small,
                deadline=ctx.deadline,
            )
            for ci, cell in enumerate(r)
        ]
        rh = max(len(cw) for cw in cell_wrapped) * cell_line_h + 16
        row_layouts.append((cell_wrapped, rh))
    table_h = sum(rh for _, rh in row_layouts) + 16

    def _draw(d: Any, top: int) -> None:
        cur_y = top
        for r_idx, (cells, rh) in enumerate(row_layouts):
            bg = (
                ctx.palette.table_header_bg
                if r_idx == 0
                else (ctx.palette.table_odd_bg if r_idx % 2 else ctx.palette.table_even_bg)
            )
            d.rectangle(
                (ctx.content_x, cur_y, ctx.content_x + ctx.content_w, cur_y + rh),
                fill=bg,
                outline=ctx.palette.table_border,
            )
            cur_x = float(ctx.content_x)
            for c_idx, cell_lines in enumerate(cells):
                w_col = col_widths[c_idx]
                if c_idx > 0:
                    d.line(
                        (cur_x, cur_y, cur_x, cur_y + rh),
                        fill=ctx.palette.table_border,
                        width=1,
                    )
                color = ctx.palette.table_header_text if r_idx == 0 else ctx.palette.table_text
                for li, cline in enumerate(cell_lines):
                    d.text(
                        (cur_x + 9, cur_y + 8 + li * cell_line_h),
                        cline,
                        font=fonts.small,
                        fill=color,
                    )
                cur_x += w_col
            cur_y += rh

    return table_h, _draw


def layout_quote_block(ctx: CardRenderContext, qtext: str) -> tuple[int, DrawOp]:
    fonts = ctx.fonts
    wrapped_q = _wrap_rich_lines(
        qtext,
        max(80.0, ctx.content_w - 28),
        fonts.body,
        fonts.body,
        fonts.inline_ascii,
        fonts.inline_cjk,
        deadline=ctx.deadline,
    )
    line_h = 31
    box_h = len(wrapped_q) * line_h + 22

    def _draw(d: Any, top: int) -> None:
        d.rounded_rectangle(
            (ctx.content_x, top, ctx.content_x + ctx.content_w, top + box_h - 10),
            radius=8,
            fill=ctx.palette.quote_bg,
        )
        d.rectangle(
            (ctx.content_x, top, ctx.content_x + 4, top + box_h - 10),
            fill=ctx.palette.quote_bar,
        )
        _draw_rich_lines(
            d,
            ctx.content_x + 18,
            top + 7,
            wrapped_q,
            line_h,
            fonts.body,
            fonts.body,
            fonts.inline_ascii,
            fonts.inline_cjk,
            ctx.palette.quote_text,
            ctx.palette,
        )

    return box_h, _draw


def layout_list_block(ctx: CardRenderContext, marker: str, item_text: str) -> tuple[int, DrawOp]:
    fonts = ctx.fonts
    indent = 30
    wrapped_l = _wrap_rich_lines(
        item_text,
        max(80.0, ctx.content_w - indent),
        fonts.body,
        fonts.body,
        fonts.inline_ascii,
        fonts.inline_cjk,
        deadline=ctx.deadline,
    )
    line_h = 32
    total_h = len(wrapped_l) * line_h + 6

    def _draw(d: Any, top: int) -> None:
        d.text((ctx.content_x + 4, top), marker, font=fonts.body, fill=ctx.palette.accent)
        _draw_rich_lines(
            d,
            ctx.content_x + indent,
            top,
            wrapped_l,
            line_h,
            fonts.body,
            fonts.body,
            fonts.inline_ascii,
            fonts.inline_cjk,
            ctx.palette.body,
            ctx.palette,
        )

    return total_h, _draw


def layout_paragraph_block(ctx: CardRenderContext, ptext: str) -> tuple[int, DrawOp]:
    fonts = ctx.fonts
    wrapped_p = _wrap_rich_lines(
        ptext,
        ctx.content_w,
        fonts.body,
        fonts.body,
        fonts.inline_ascii,
        fonts.inline_cjk,
        deadline=ctx.deadline,
    )
    line_h = 32
    total_h = len(wrapped_p) * line_h + 12

    def _draw(d: Any, top: int) -> None:
        _draw_rich_lines(
            d,
            ctx.content_x,
            top,
            wrapped_p,
            line_h,
            fonts.body,
            fonts.body,
            fonts.inline_ascii,
            fonts.inline_cjk,
            ctx.palette.body,
            ctx.palette,
        )

    return total_h, _draw


def layout_block(ctx: CardRenderContext, block: tuple[Any, ...]) -> tuple[int, DrawOp]:
    kind = block[0]
    if kind == "heading":
        return layout_heading_block(ctx, block[1], block[2])
    if kind == "code":
        return layout_code_block(ctx, block[1], block[2])
    if kind == "table":
        return layout_table_block(ctx, block[1])
    if kind == "quote":
        return layout_quote_block(ctx, block[1])
    if kind == "list":
        return layout_list_block(ctx, block[1], block[2])
    return layout_paragraph_block(ctx, block[1])
