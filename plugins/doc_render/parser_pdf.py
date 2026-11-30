"""Sandboxed in-memory PDF parser and FlateDecode bomb preflight for `doc_render`."""

from __future__ import annotations

import io
import re
import zlib
from typing import Any

from .parser_core import (
    MAX_PDF_EXTRACT_CHARS,
    MAX_PDF_PAGES,
    MAX_PDF_PREFLIGHT_STREAMS,
    MAX_PDF_STREAM_BYTES,
    MAX_PDF_TOTAL_DECOMPRESSED_BYTES,
    DocumentParseError,
    ParsedDocument,
    _check_deadline,
    _clean_extracted_text,
    _excerpt_text,
)

_PDF_PAGE_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\n?endstream", re.DOTALL)
_PDF_BT_ET_RE = re.compile(rb"\bBT\b(.*?)\bET\b", re.DOTALL)


def _decode_pdf_literal(data: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b == 0x5C and i + 1 < n:  # backslash escape
            nxt = data[i + 1]
            if nxt == ord("n"):
                out.append(0x0A)
                i += 2
            elif nxt == ord("r"):
                out.append(0x0D)
                i += 2
            elif nxt == ord("t"):
                out.append(0x09)
                i += 2
            elif nxt == ord("b"):
                out.append(0x08)
                i += 2
            elif nxt == ord("f"):
                out.append(0x0C)
                i += 2
            elif nxt in (ord("("), ord(")"), ord("\\")):
                out.append(nxt)
                i += 2
            elif nxt in (0x0A, 0x0D):
                i += 2
                if nxt == 0x0D and i < n and data[i] == 0x0A:
                    i += 1
            elif ord("0") <= nxt <= ord("7"):
                oct_digits = bytes([nxt])
                i += 2
                for _ in range(2):
                    if i < n and ord("0") <= data[i] <= ord("7"):
                        oct_digits += bytes([data[i]])
                        i += 1
                    else:
                        break
                out.append(int(oct_digits, 8) & 0xFF)
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(b)
            i += 1
    raw_bytes = bytes(out)
    if raw_bytes.startswith(b"\xfe\xff"):
        return raw_bytes[2:].decode("utf-16-be", errors="replace")
    try:
        return raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return raw_bytes.decode("latin-1", errors="replace")


def _decode_pdf_hex(hex_bytes: bytes) -> str:
    cleaned = re.sub(rb"\s+", b"", hex_bytes)
    if not cleaned:
        return ""
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        raw = bytes.fromhex(cleaned.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return ""
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def _extract_pdf_text_operators(stream_data: bytes, *, deadline: float | None = None) -> list[str]:
    fragments: list[str] = []
    for bt_match in _PDF_BT_ET_RE.finditer(stream_data):
        _check_deadline(deadline)
        block = bt_match.group(1)
        i = 0
        n = len(block)
        line_parts: list[str] = []
        while i < n:
            ch = block[i]
            if ch == ord("("):
                depth = 1
                start = i + 1
                i += 1
                while i < n and depth > 0:
                    if block[i] == 0x5C:
                        i += 2
                        continue
                    if block[i] == ord("("):
                        depth += 1
                    elif block[i] == ord(")"):
                        depth -= 1
                    i += 1
                end = i - 1 if depth == 0 else n
                decoded = _decode_pdf_literal(block[start:end])
                if decoded:
                    line_parts.append(decoded)
            elif ch == ord("<") and (i + 1 >= n or block[i + 1] != ord("<")):
                end = block.find(b">", i + 1)
                if end == -1:
                    break
                decoded = _decode_pdf_hex(block[i + 1 : end])
                if decoded:
                    line_parts.append(decoded)
                i = end + 1
            else:
                i += 1
        joined = "".join(line_parts).strip()
        if joined:
            fragments.append(joined)
    return fragments


def _parse_pdf_stdlib_fallback(
    raw: bytes,
    *,
    max_chars: int,
    deadline: float | None = None,
) -> ParsedDocument:
    """Bounded pure-Python PDF text extractor used when optional ``pypdf`` is absent."""
    if b"/Encrypt" in raw:
        raise DocumentParseError("pdf_parse_failed", "encrypted pdf unsupported")
    has_structure = (
        b"endobj" in raw or b"%%EOF" in raw or bool(_PDF_PAGE_RE.search(raw)) or b"BT" in raw
    )
    if not has_structure:
        raise DocumentParseError("pdf_parse_failed", "malformed pdf structure")

    page_matches = _PDF_PAGE_RE.findall(raw)
    total_pages = len(page_matches) if page_matches else 1
    pages_truncated = total_pages > MAX_PDF_PAGES

    texts: list[str] = []
    extracted_chars = 0
    text_streams_seen = 0
    streams_scanned = 0
    max_scan_streams = MAX_PDF_PAGES * 4

    for match in _PDF_STREAM_RE.finditer(raw):
        _check_deadline(deadline)
        if streams_scanned >= max_scan_streams or text_streams_seen >= MAX_PDF_PAGES:
            pages_truncated = True
            break
        streams_scanned += 1
        stream_bytes = match.group(1)
        header_window = raw[max(0, match.start() - 512) : match.start()]
        if b"/FlateDecode" in header_window:
            try:
                decompressor = zlib.decompressobj()
                content = decompressor.decompress(stream_bytes, MAX_PDF_STREAM_BYTES + 1)
                if len(content) > MAX_PDF_STREAM_BYTES or decompressor.unconsumed_tail:
                    raise DocumentParseError("pdf_parse_failed", "pdf stream bomb rejected")
            except DocumentParseError:
                raise
            except zlib.error:
                continue
        else:
            content = stream_bytes[:MAX_PDF_STREAM_BYTES]

        stream_frags = _extract_pdf_text_operators(content, deadline=deadline)
        if stream_frags:
            text_streams_seen += 1
            for frag in stream_frags:
                texts.append(frag)
                extracted_chars += len(frag) + 1
                if extracted_chars >= MAX_PDF_EXTRACT_CHARS:
                    pages_truncated = True
                    break
        if extracted_chars >= MAX_PDF_EXTRACT_CHARS:
            break

    if not texts and b"BT" in raw and b"ET" in raw:
        for frag in _extract_pdf_text_operators(raw, deadline=deadline):
            texts.append(frag)
            extracted_chars += len(frag) + 1
            if extracted_chars >= MAX_PDF_EXTRACT_CHARS:
                pages_truncated = True
                break

    if not texts and not page_matches and b"endobj" not in raw:
        raise DocumentParseError("pdf_parse_failed", "unreadable pdf")

    combined = _clean_extracted_text("\n".join(texts))
    if not combined:
        combined = f"[PDF 文档共 {total_pages} 页，未提取到可复制文本（可能为扫描件或纯图片）]"
    excerpt, excerpt_truncated = _excerpt_text(combined, max_chars)
    return ParsedDocument(
        content=excerpt,
        char_count=len(excerpt),
        byte_size=len(raw),
        encoding="utf-8",
        format="pdf",
        truncated=pages_truncated or excerpt_truncated,
        pages=total_pages,
    )


def _preflight_pdf_flate_streams(raw: bytes, *, deadline: float | None = None) -> None:
    """Bounded FlateDecode pre-scan defending both pypdf and fallback paths against stream bombs."""
    total_decompressed = 0
    flate_streams = 0
    for match in _PDF_STREAM_RE.finditer(raw):
        _check_deadline(deadline)
        header_window = raw[max(0, match.start() - 512) : match.start()]
        if b"/FlateDecode" not in header_window:
            continue
        flate_streams += 1
        if flate_streams > MAX_PDF_PREFLIGHT_STREAMS:
            raise DocumentParseError("pdf_parse_failed", "too many pdf compressed streams")
        stream_bytes = match.group(1)
        remaining = MAX_PDF_TOTAL_DECOMPRESSED_BYTES - total_decompressed
        stream_cap = min(MAX_PDF_STREAM_BYTES, remaining)
        if stream_cap < 0:
            raise DocumentParseError("pdf_parse_failed", "pdf total stream bomb rejected")
        try:
            decompressor = zlib.decompressobj()
            content = decompressor.decompress(stream_bytes, stream_cap + 1)
            if len(content) > stream_cap or decompressor.unconsumed_tail:
                raise DocumentParseError("pdf_parse_failed", "pdf stream bomb rejected")
            total_decompressed += len(content)
            if total_decompressed > MAX_PDF_TOTAL_DECOMPRESSED_BYTES:
                raise DocumentParseError("pdf_parse_failed", "pdf total stream bomb rejected")
        except DocumentParseError:
            raise
        except zlib.error:
            continue


def _tighten_pypdf_zlib_cap(pypdf_mod: Any) -> None:
    """Clamp ``pypdf.filters.ZLIB_MAX_OUTPUT_LENGTH`` (default 75 MiB) to MAX_PDF_STREAM_BYTES."""
    filters_mod = getattr(pypdf_mod, "filters", None)
    if filters_mod is None:
        try:
            import pypdf.filters as filters_mod  # type: ignore[import-not-found]
        except ImportError:
            filters_mod = None
    if filters_mod is not None and hasattr(filters_mod, "ZLIB_MAX_OUTPUT_LENGTH"):
        current = getattr(filters_mod, "ZLIB_MAX_OUTPUT_LENGTH", None)
        if not isinstance(current, int) or current <= 0 or current > MAX_PDF_STREAM_BYTES:
            filters_mod.ZLIB_MAX_OUTPUT_LENGTH = MAX_PDF_STREAM_BYTES


def _parse_pdf(
    raw: bytes,
    *,
    max_chars: int,
    deadline: float | None = None,
) -> ParsedDocument:
    if not raw or b"%PDF-" not in raw[:1024]:
        raise DocumentParseError("invalid_document", "missing pdf magic header")

    _preflight_pdf_flate_streams(raw, deadline=deadline)

    try:
        import pypdf  # type: ignore[import-not-found]
    except ImportError:
        return _parse_pdf_stdlib_fallback(raw, max_chars=max_chars, deadline=deadline)

    _tighten_pypdf_zlib_cap(pypdf)

    try:
        reader = pypdf.PdfReader(io.BytesIO(raw), strict=False)
        if reader.is_encrypted:
            try:
                decrypted = reader.decrypt("")
            except Exception:
                decrypted = 0
            if not decrypted:
                raise DocumentParseError("pdf_parse_failed", "encrypted pdf")
        total_pages = len(reader.pages)
        if total_pages <= 0:
            raise DocumentParseError("pdf_parse_failed", "empty pdf")

        pages_truncated = total_pages > MAX_PDF_PAGES
        parts: list[str] = []
        extracted_chars = 0
        for idx in range(min(total_pages, MAX_PDF_PAGES)):
            _check_deadline(deadline)
            page_text = (reader.pages[idx].extract_text() or "").strip()
            if page_text:
                parts.append(page_text)
                extracted_chars += len(page_text) + 1
                if extracted_chars >= MAX_PDF_EXTRACT_CHARS:
                    pages_truncated = True
                    break
    except DocumentParseError:
        raise
    except Exception:
        raise DocumentParseError("pdf_parse_failed") from None

    combined = _clean_extracted_text("\n\n".join(parts))
    if not combined:
        combined = f"[PDF 文档共 {total_pages} 页，未提取到可复制文本（可能为扫描件或纯图片）]"
    excerpt, excerpt_truncated = _excerpt_text(combined, max_chars)
    return ParsedDocument(
        content=excerpt,
        char_count=len(excerpt),
        byte_size=len(raw),
        encoding="utf-8",
        format="pdf",
        truncated=pages_truncated or excerpt_truncated,
        pages=total_pages,
    )
