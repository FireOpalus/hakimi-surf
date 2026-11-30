"""Font loading, Markdown block/inline tokenization, and linear text wrapping for cards."""

from __future__ import annotations

import functools
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import ImageFont

from .card_themes import MAX_INPUT_CHARS, CardPalette

TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
FENCE_START_RE = re.compile(r"^\s*```([A-Za-z0-9_+#.\-]*)\s*$")
FENCE_END_RE = re.compile(r"^\s*```\s*$")


@functools.lru_cache(maxsize=48)
def _load_font(paths: tuple[str, ...], size: int) -> ImageFont.ImageFont:
    chosen = next((p for p in paths if Path(p).is_file()), None)
    return ImageFont.truetype(chosen, size) if chosen else ImageFont.load_default(size=size)


def _split_runs(text: str, font_ascii: Any, font_cjk: Any) -> list[tuple[str, Any]]:
    if font_ascii is font_cjk:
        return [(text, font_cjk)] if text else []
    return [
        (part, font_ascii if part.isascii() else font_cjk)
        for part in re.findall(r"[\x00-\x7f]+|[^\x00-\x7f]+", text)
    ]


def _mixed_width(text: str, font_ascii: Any, font_cjk: Any) -> float:
    return sum(font.getlength(part) for part, font in _split_runs(text, font_ascii, font_cjk))


def _draw_mixed(
    draw: Any, xy: tuple[float, float], text: str, font_ascii: Any, font_cjk: Any, fill: str
) -> None:
    x, y = xy
    if font_ascii is font_cjk:
        draw.text((x, y), text, font=font_cjk, fill=fill)
        return
    base_asc, _ = font_cjk.getmetrics()
    ascii_asc, _ = font_ascii.getmetrics()
    for part, font in _split_runs(text, font_ascii, font_cjk):
        offset_y = (base_asc - ascii_asc) if font is font_ascii else 0
        draw.text((x, y + offset_y), part, font=font, fill=fill)
        x += font.getlength(part)


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("card rendering timed out")


def _fit_prefix_end(
    text: str,
    start: int,
    max_width: float,
    measure: Callable[[str], float],
    *,
    hint: int = 0,
) -> int:
    """Return maximal end index in ``[start + 1, len(text)]`` whose width <= ``max_width``."""
    n = len(text)
    if start + 1 >= n:
        return n

    lo = start + 1
    if hint > 1:
        probe = min(n, start + hint)
        if measure(text[start:probe]) <= max_width:
            lo = probe
            if lo >= n:
                return n
            step = 1
            hi = n
            while lo < n:
                nxt = min(n, lo + step)
                if measure(text[start:nxt]) <= max_width:
                    lo = nxt
                    step *= 2
                else:
                    hi = nxt
                    break
            else:
                return n
        else:
            hi = probe
            step = 1
            while hi > start + 1:
                prev = max(start + 1, hi - step)
                if measure(text[start:prev]) <= max_width:
                    lo = prev
                    break
                hi = prev
                step *= 2
            else:
                return start + 1
    else:
        step = 1
        hi = n
        while lo < n:
            nxt = min(n, lo + step)
            if measure(text[start:nxt]) <= max_width:
                lo = nxt
                step *= 2
            else:
                hi = nxt
                break
        else:
            return n

    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if measure(text[start:mid]) <= max_width:
            lo = mid
        else:
            hi = mid
    return lo


def _wrap_line(
    text: str,
    max_width: float,
    font_ascii: Any,
    font_cjk: Any,
    *,
    deadline: float | None = None,
) -> list[str]:
    if not text:
        return [""]
    measure: Callable[[str], float] = (
        font_cjk.getlength
        if font_ascii is font_cjk
        else (lambda s: _mixed_width(s, font_ascii, font_cjk))
    )
    lines: list[str] = []
    pos = 0
    n = len(text)
    hint = 0
    while pos < n:
        if deadline is not None and (len(lines) & 7) == 0:
            _check_deadline(deadline)
        end = _fit_prefix_end(text, pos, max_width, measure, hint=hint)
        lines.append(text[pos:end])
        hint = end - pos
        pos = end
    return lines


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]
    cells = re.split(r"(?<!\\)\|", stripped)
    return [c.replace("\\|", "|").strip() for c in cells]


def _tokenize_inline(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pattern = re.compile(r"`([^`\n]+)`|\*\*([^*\n]+)\*\*")
    pos = 0
    for match in pattern.finditer(text):
        if match.start() > pos:
            tokens.append(("text", text[pos : match.start()]))
        if match.group(1) is not None:
            tokens.append(("code", match.group(1)))
        elif match.group(2) is not None:
            tokens.append(("bold", match.group(2)))
        pos = match.end()
    if pos < len(text):
        tokens.append(("text", text[pos:]))
    return tokens or [("text", "")]


def _wrap_rich_lines(
    text: str,
    max_width: float,
    font_text: Any,
    font_bold: Any,
    font_code_ascii: Any,
    font_code_cjk: Any,
    *,
    deadline: float | None = None,
) -> list[list[tuple[str, str, float]]]:
    lines: list[list[tuple[str, str, float]]] = [[]]
    cur_width = 0.0

    def seg_width(kind: str, chunk: str) -> float:
        if kind == "code":
            return _mixed_width(chunk, font_code_ascii, font_code_cjk) + 12
        font = font_bold if kind == "bold" else font_text
        return font.getlength(chunk)

    for para_idx, para in enumerate(text.splitlines() or [""]):
        _check_deadline(deadline)
        if para_idx > 0:
            lines.append([])
            cur_width = 0.0
        for kind, content in _tokenize_inline(para):
            if kind == "code":
                total_w = seg_width("code", content)
                if cur_width and cur_width + total_w > max_width:
                    lines.append([])
                    cur_width = 0.0
                if total_w <= max_width:
                    lines[-1].append(("code", content, total_w))
                    cur_width += total_w
                    continue
                for wrapped in _wrap_line(
                    content,
                    max(80.0, max_width - 14),
                    font_code_ascii,
                    font_code_cjk,
                    deadline=deadline,
                ):
                    w = seg_width("code", wrapped)
                    if lines[-1]:
                        lines.append([])
                    lines[-1].append(("code", wrapped, w))
                    cur_width = w
                continue
            font = font_bold if kind == "bold" else font_text
            measure = font.getlength
            pos = 0
            n = len(content)
            hint = 0
            while pos < n:
                if deadline is not None and (len(lines) & 7) == 0:
                    _check_deadline(deadline)
                avail = max_width - cur_width
                if lines[-1] and measure(content[pos : pos + 1]) > avail:
                    lines.append([])
                    cur_width = 0.0
                    avail = max_width
                end = _fit_prefix_end(content, pos, avail, measure, hint=hint)
                seg = content[pos:end]
                seg_w = measure(seg)
                lines[-1].append((kind, seg, seg_w))
                if end < n:
                    hint = end - pos
                    lines.append([])
                    cur_width = 0.0
                else:
                    cur_width += seg_w
                pos = end
    return lines


def _parse_blocks(text: str) -> list[tuple[Any, ...]]:
    lines = text[:MAX_INPUT_CHARS].replace("\r\n", "\n").split("\n")
    blocks: list[tuple[Any, ...]] = []
    para_buf: list[str] = []
    i, code_lines_used = 0, 0

    def flush_para() -> None:
        nonlocal para_buf
        if para_buf:
            blocks.append(("para", "\n".join(para_buf)))
            para_buf = []

    while i < len(lines):
        line = lines[i]
        fence = FENCE_START_RE.match(line)
        if fence:
            flush_para()
            lang = fence.group(1) or "code"
            i += 1
            code_lines: list[str] = []
            while i < len(lines) and not FENCE_END_RE.match(lines[i]):
                if code_lines_used < 120:
                    code_lines.append(lines[i])
                    code_lines_used += 1
                i += 1
            if i < len(lines) and FENCE_END_RE.match(lines[i]):
                i += 1
            blocks.append(("code", lang[:24], code_lines or [""]))
            continue

        if i + 2 < len(lines) and "|" in line and TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)[:8]
            if len(headers) >= 2:
                flush_para()
                ncols = len(headers)
                rows = [headers]
                i += 2
                while i < len(lines) and "|" in lines[i] and len(rows) < 41:
                    row = _split_table_row(lines[i])[:ncols]
                    while len(row) < ncols:
                        row.append("")
                    rows.append(row)
                    i += 1
                blocks.append(("table", rows))
                continue

        heading = re.match(r"^(#{1,3})\s+(.+)$", line)
        if heading:
            flush_para()
            blocks.append(("heading", len(heading.group(1)), heading.group(2).strip()))
            i += 1
            continue

        if line.lstrip().startswith(">"):
            flush_para()
            quotes: list[str] = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                quotes.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            blocks.append(("quote", "\n".join(quotes)))
            continue

        lst = re.match(r"^\s*(?:[-*]|(\d+\.))\s+(.+)$", line)
        if lst:
            flush_para()
            marker = lst.group(1) or "•"
            blocks.append(("list", marker, lst.group(2).strip()))
            i += 1
            continue

        if not line.strip():
            flush_para()
            i += 1
            continue

        para_buf.append(line)
        i += 1
    flush_para()
    return blocks or [("para", "")]


def _draw_rich_lines(
    draw: Any,
    x0: float,
    y0: float,
    lines: list[list[tuple[str, str, float]]],
    line_h: int,
    font_text: Any,
    font_bold: Any,
    font_ca: Any,
    font_cc: Any,
    fill: str,
    palette: CardPalette,
) -> None:
    for row_idx, segments in enumerate(lines):
        cur_x = float(x0)
        cur_y = y0 + row_idx * line_h
        for kind, seg, seg_w in segments:
            if kind == "code":
                draw.rounded_rectangle(
                    (cur_x + 2, cur_y + 2, cur_x + seg_w - 2, cur_y + line_h - 3),
                    radius=5,
                    fill=palette.inline_code_bg,
                )
                _draw_mixed(
                    draw, (cur_x + 6, cur_y + 2), seg, font_ca, font_cc, palette.inline_code_text
                )
            elif kind == "bold":
                draw.text((cur_x, cur_y), seg, font=font_bold, fill=palette.bold)
            else:
                draw.text((cur_x, cur_y), seg, font=font_text, fill=fill)
            cur_x += seg_w
