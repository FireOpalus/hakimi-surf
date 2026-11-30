"""Sandboxed in-memory document parser for plain text, PDF, DOCX, XLSX, and PPTX.

Security invariants:
- Strictly payload-only: never opens local filesystem paths or performs network I/O.
- Hard bounds on input size, ZIP entries/decompressed bytes/compression ratio, and path traversal.
- Custom Expat XML parser forbidding DOCTYPE/ENTITY/external entities and enforcing depth/node caps.
- Hard bounds on PDF page count, FlateDecode stream expansion, extracted characters, and runtime.
"""

from __future__ import annotations

import time

from .parser_core import (
    _CONTROL_RE,
    _DRIVE_PREFIX_RE,
    _XML_FORBIDDEN_DECL_RE,
    _ZIP_RATIO_MIN_BYTES,
    ALLOWED_RICH_DOC_EXTENSIONS,
    ALLOWED_SPECIAL_FILENAMES,
    ALLOWED_TEXT_EXTENSIONS,
    DEFAULT_MAX_CHARS,
    MAX_DOCUMENT_BYTES,
    MAX_MAX_CHARS,
    MAX_PDF_EXTRACT_CHARS,
    MAX_PDF_PAGES,
    MAX_PDF_PREFLIGHT_STREAMS,
    MAX_PDF_STREAM_BYTES,
    MAX_PDF_TOTAL_DECOMPRESSED_BYTES,
    MAX_PPTX_SLIDES,
    MAX_TEXT_BYTES,
    MAX_XLSX_COLS,
    MAX_XLSX_ROWS_PER_SHEET,
    MAX_XLSX_SHARED_STRINGS,
    MAX_XLSX_SHEETS,
    MAX_XML_BYTES,
    MAX_XML_DEPTH,
    MAX_XML_NODES,
    MAX_XML_TEXT_CHARS,
    MAX_ZIP_COMPRESSION_RATIO,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES,
    MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES,
    MIN_MAX_CHARS,
    DocumentParseError,
    ParsedDocument,
    _check_deadline,
    _clean_extracted_text,
    _excerpt_text,
    _parse_plain_text,
    _parse_xml_safe,
    _SafeZipArchive,
    _validate_zip_member_name,
    validate_document_filename,
)
from .parser_ooxml import (
    _CELL_REF_COL_RE,
    _NS_A,
    _NS_R,
    _NS_SS,
    _NS_W,
    _SLIDE_XML_RE,
    _WORKSHEET_XML_RE,
    _col_letters_to_index,
    _extract_docx_paragraph,
    _extract_drawingml_lines,
    _parse_docx,
    _parse_pptx,
    _parse_xlsx,
    _resolve_ooxml_target,
)
from .parser_pdf import (
    _PDF_BT_ET_RE,
    _PDF_PAGE_RE,
    _PDF_STREAM_RE,
    _decode_pdf_hex,
    _decode_pdf_literal,
    _extract_pdf_text_operators,
    _parse_pdf,
    _parse_pdf_stdlib_fallback,
    _preflight_pdf_flate_streams,
    _tighten_pypdf_zlib_cap,
)


def parse_document_bytes(
    raw: bytes,
    filename: str,
    *,
    mime_type: str = "",
    max_chars: int = DEFAULT_MAX_CHARS,
    max_bytes: int = MAX_DOCUMENT_BYTES,
    timeout_seconds: float | None = None,
) -> ParsedDocument:
    """Parse bounded in-memory document bytes with strict format and security validation."""
    del mime_type  # Untrusted hint; trust validated extension + magic bytes only.
    if not isinstance(raw, (bytes, bytearray)):
        raise DocumentParseError("invalid_document", "raw payload must be bytes")
    raw_bytes = bytes(raw)
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise DocumentParseError("invalid_document", "invalid max_chars")
    if not (MIN_MAX_CHARS <= max_chars <= MAX_MAX_CHARS):
        raise DocumentParseError("invalid_document", "max_chars out of range")

    _, doc_kind = validate_document_filename(filename)
    hard_cap = min(max(1, int(max_bytes)), MAX_DOCUMENT_BYTES)
    if doc_kind == "text":
        hard_cap = min(hard_cap, MAX_TEXT_BYTES)
    if len(raw_bytes) > hard_cap:
        raise DocumentParseError("oversized")

    deadline = (
        time.monotonic() + float(timeout_seconds)
        if timeout_seconds is not None and timeout_seconds > 0
        else None
    )

    if doc_kind == "text":
        return _parse_plain_text(raw_bytes, max_chars=max_chars, deadline=deadline)
    if doc_kind == "pdf":
        return _parse_pdf(raw_bytes, max_chars=max_chars, deadline=deadline)
    if doc_kind == "docx":
        return _parse_docx(raw_bytes, max_chars=max_chars, deadline=deadline)
    if doc_kind == "xlsx":
        return _parse_xlsx(raw_bytes, max_chars=max_chars, deadline=deadline)
    if doc_kind == "pptx":
        return _parse_pptx(raw_bytes, max_chars=max_chars, deadline=deadline)
    raise DocumentParseError("unsupported_extension")


__all__ = [
    "_CELL_REF_COL_RE",
    "_CONTROL_RE",
    "_DRIVE_PREFIX_RE",
    "_NS_A",
    "_NS_R",
    "_NS_SS",
    "_NS_W",
    "_PDF_BT_ET_RE",
    "_PDF_PAGE_RE",
    "_PDF_STREAM_RE",
    "_SLIDE_XML_RE",
    "_WORKSHEET_XML_RE",
    "_XML_FORBIDDEN_DECL_RE",
    "_ZIP_RATIO_MIN_BYTES",
    "ALLOWED_RICH_DOC_EXTENSIONS",
    "ALLOWED_SPECIAL_FILENAMES",
    "ALLOWED_TEXT_EXTENSIONS",
    "DEFAULT_MAX_CHARS",
    "MAX_DOCUMENT_BYTES",
    "MAX_MAX_CHARS",
    "MAX_PDF_EXTRACT_CHARS",
    "MAX_PDF_PAGES",
    "MAX_PDF_PREFLIGHT_STREAMS",
    "MAX_PDF_STREAM_BYTES",
    "MAX_PDF_TOTAL_DECOMPRESSED_BYTES",
    "MAX_PPTX_SLIDES",
    "MAX_TEXT_BYTES",
    "MAX_XLSX_COLS",
    "MAX_XLSX_ROWS_PER_SHEET",
    "MAX_XLSX_SHARED_STRINGS",
    "MAX_XLSX_SHEETS",
    "MAX_XML_BYTES",
    "MAX_XML_DEPTH",
    "MAX_XML_NODES",
    "MAX_XML_TEXT_CHARS",
    "MAX_ZIP_COMPRESSION_RATIO",
    "MAX_ZIP_ENTRIES",
    "MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES",
    "MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES",
    "MIN_MAX_CHARS",
    "DocumentParseError",
    "ParsedDocument",
    "_SafeZipArchive",
    "_check_deadline",
    "_clean_extracted_text",
    "_col_letters_to_index",
    "_decode_pdf_hex",
    "_decode_pdf_literal",
    "_excerpt_text",
    "_extract_docx_paragraph",
    "_extract_drawingml_lines",
    "_extract_pdf_text_operators",
    "_parse_docx",
    "_parse_pdf",
    "_parse_pdf_stdlib_fallback",
    "_parse_plain_text",
    "_parse_pptx",
    "_parse_xlsx",
    "_parse_xml_safe",
    "_preflight_pdf_flate_streams",
    "_resolve_ooxml_target",
    "_tighten_pypdf_zlib_cap",
    "_validate_zip_member_name",
    "parse_document_bytes",
    "validate_document_filename",
]
