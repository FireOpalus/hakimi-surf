"""Core security bounds, safe in-memory ZIP/XML readers, and plain-text parser for `doc_render`.

Security invariants:
- Strictly payload-only: never opens local filesystem paths or performs network I/O.
- Hard bounds on input size, ZIP entries/decompressed bytes/compression ratio, and path traversal.
- Custom Expat XML parser forbidding DOCTYPE/ENTITY/external entities and enforcing depth/node caps.
"""

from __future__ import annotations

import io
import re
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from xml.parsers import expat

MAX_DOCUMENT_BYTES = 15 * 1024 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
MIN_MAX_CHARS = 256
MAX_MAX_CHARS = 16_000
DEFAULT_MAX_CHARS = 3_200

# ZIP bomb & OOXML container hardening limits
MAX_ZIP_ENTRIES = 512
MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES = 10 * 1024 * 1024
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 32 * 1024 * 1024
MAX_ZIP_COMPRESSION_RATIO = 100.0
_ZIP_RATIO_MIN_BYTES = 512 * 1024

# Safe XML hardening limits
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_XML_DEPTH = 64
MAX_XML_NODES = 120_000
MAX_XML_TEXT_CHARS = 2_000_000

# Office & PDF extraction bounds
MAX_PDF_PAGES = 50
MAX_PDF_EXTRACT_CHARS = 200_000
MAX_PDF_STREAM_BYTES = 8 * 1024 * 1024
MAX_PDF_TOTAL_DECOMPRESSED_BYTES = MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES
MAX_PDF_PREFLIGHT_STREAMS = 512
MAX_XLSX_SHEETS = 20
MAX_XLSX_ROWS_PER_SHEET = 500
MAX_XLSX_COLS = 50
MAX_XLSX_SHARED_STRINGS = 100_000
MAX_PPTX_SLIDES = 100

ALLOWED_TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".log",
        ".md",
        ".markdown",
        ".rst",
        ".csv",
        ".tsv",
        ".py",
        ".pyi",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".sh",
        ".bash",
        ".zsh",
        ".sql",
        ".html",
        ".htm",
        ".css",
        ".xml",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".rs",
        ".go",
        ".java",
        ".kt",
        ".swift",
        ".rb",
        ".php",
        ".lua",
    }
)
ALLOWED_SPECIAL_FILENAMES = frozenset({"dockerfile", ".gitignore", ".env.example"})
ALLOWED_RICH_DOC_EXTENSIONS = frozenset({".pdf", ".docx", ".xlsx", ".pptx"})

_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_XML_FORBIDDEN_DECL_RE = re.compile(
    rb"<!\s*(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST|NOTATION)\b",
    re.IGNORECASE,
)


class DocumentParseError(Exception):
    """Constant-code document parsing or security validation failure."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message or code
        super().__init__(self.code)


@dataclass(frozen=True)
class ParsedDocument:
    """Normalized bounded document extraction output."""

    content: str
    char_count: int
    byte_size: int
    encoding: str
    format: str
    truncated: bool
    pages: int | None = None

    def to_result_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "content": self.content,
            "char_count": self.char_count,
            "byte_size": self.byte_size,
            "encoding": self.encoding,
            "format": self.format,
            "truncated": self.truncated,
        }
        if self.pages is not None:
            out["pages"] = self.pages
        return out


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise DocumentParseError("parse_timeout")


def _clean_extracted_text(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_RE.sub("", normalized).strip()


def _excerpt_text(text: str, max_chars: int) -> tuple[str, bool]:
    cap = min(max(int(max_chars), MIN_MAX_CHARS), MAX_MAX_CHARS)
    total = len(text)
    if total <= cap:
        return text, False
    if cap == DEFAULT_MAX_CHARS:
        head_len = 1000
        tail_len = 2100
    else:
        usable = max(64, cap - 48)
        head_len = usable // 3
        tail_len = usable - head_len
    omitted = total - (head_len + tail_len)
    excerpt = f"{text[:head_len]}\n... [中间省略 {omitted} 字] ...\n{text[-tail_len:]}"
    return excerpt, True


def validate_document_filename(filename: str) -> tuple[str, str]:
    """Validate a caller-supplied filename (basename only) and return ``(clean_name, doc_kind)``."""
    if not isinstance(filename, str):
        raise DocumentParseError("invalid_document", "filename must be a string")
    raw = filename.strip()
    if not raw or len(raw) > 255:
        raise DocumentParseError("invalid_document", "invalid filename length")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise DocumentParseError("invalid_document", "control character in filename")
    # Reject arbitrary local paths, traversal segments, and Windows drive prefixes.
    if (
        "/" in raw
        or "\\" in raw
        or ":" in raw
        or raw in {".", ".."}
        or ".." in raw.split("/")
        or raw.startswith("..")
    ):
        raise DocumentParseError("invalid_document", "path traversal rejected")

    lower = raw.lower()
    if lower == ".env" or (lower.startswith(".env.") and lower != ".env.example"):
        raise DocumentParseError("unsupported_extension")
    if lower in ALLOWED_SPECIAL_FILENAMES:
        return raw, "text"
    suffix = PurePosixPath(lower).suffix
    if suffix in ALLOWED_TEXT_EXTENSIONS:
        return raw, "text"
    if suffix == ".pdf":
        return raw, "pdf"
    if suffix == ".docx":
        return raw, "docx"
    if suffix == ".xlsx":
        return raw, "xlsx"
    if suffix == ".pptx":
        return raw, "pptx"
    raise DocumentParseError("unsupported_extension")


def _validate_zip_member_name(name: str) -> str:
    if not isinstance(name, str) or not name or len(name) > 512:
        raise DocumentParseError("invalid_document", "invalid zip entry name")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise DocumentParseError("invalid_document", "control char in zip entry")
    if name.startswith(("/", "\\")) or _DRIVE_PREFIX_RE.match(name):
        raise DocumentParseError("invalid_document", "absolute zip entry path")
    normalized = name.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if any(part in {"..", ""} for part in parts):
        raise DocumentParseError("invalid_document", "zip path traversal")
    return normalized


class _SafeZipArchive:
    """Bounded in-memory ZIP reader defending against zip bombs, symlinks, and path traversal."""

    def __init__(self, raw: bytes, *, deadline: float | None = None) -> None:
        if not raw or not raw.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            raise DocumentParseError("invalid_document", "not a zip archive")
        self._raw_size = len(raw)
        self._deadline = deadline
        self._actual_total_bytes = 0
        try:
            self._zf = zipfile.ZipFile(io.BytesIO(raw), "r")
        except zipfile.LargeZipFile:
            raise DocumentParseError("zip_bomb_detected") from None
        except (zipfile.BadZipFile, OSError, ValueError):
            raise DocumentParseError("invalid_document") from None

        self._entries: dict[str, zipfile.ZipInfo] = {}
        try:
            self._validate_directory()
        except BaseException:
            self._zf.close()
            raise

    def __enter__(self) -> _SafeZipArchive:
        return self

    def __exit__(self, *_: Any) -> None:
        self._zf.close()

    def _validate_directory(self) -> None:
        infos = self._zf.infolist()
        if not infos:
            raise DocumentParseError("invalid_document", "empty zip archive")
        if len(infos) > MAX_ZIP_ENTRIES:
            raise DocumentParseError("zip_bomb_detected", "too many zip entries")

        declared_total = 0
        for info in infos:
            _check_deadline(self._deadline)
            if info.flag_bits & 0x1:
                raise DocumentParseError("invalid_document", "encrypted zip unsupported")
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise DocumentParseError("invalid_document", "zip symlink rejected")
            norm_name = _validate_zip_member_name(info.filename)
            if info.file_size < 0 or info.compress_size < 0:
                raise DocumentParseError("zip_bomb_detected", "negative zip size")
            if info.file_size > MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES:
                raise DocumentParseError("zip_bomb_detected", "zip entry too large")
            declared_total += info.file_size
            if declared_total > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                raise DocumentParseError("zip_bomb_detected", "zip total size too large")
            if info.file_size > _ZIP_RATIO_MIN_BYTES:
                if info.compress_size == 0 or (
                    info.file_size / info.compress_size > MAX_ZIP_COMPRESSION_RATIO
                ):
                    raise DocumentParseError("zip_bomb_detected", "zip compression ratio exceeded")
            if not info.is_dir():
                self._entries[norm_name] = info

        if (
            declared_total > _ZIP_RATIO_MIN_BYTES * 4
            and (declared_total / max(self._raw_size, 1)) > MAX_ZIP_COMPRESSION_RATIO
        ):
            raise DocumentParseError("zip_bomb_detected", "zip overall ratio exceeded")

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._entries.keys())

    def has(self, name: str) -> bool:
        return name in self._entries

    def read_entry(self, name: str, *, max_bytes: int = MAX_XML_BYTES) -> bytes:
        info = self._entries.get(name)
        if info is None:
            raise DocumentParseError("invalid_document", f"missing entry {name}")
        entry_cap = min(max_bytes, MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES)
        buf = bytearray()
        try:
            with self._zf.open(info, "r") as stream:
                while True:
                    _check_deadline(self._deadline)
                    chunk = stream.read(65_536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    self._actual_total_bytes += len(chunk)
                    if len(buf) > entry_cap:
                        raise DocumentParseError("zip_bomb_detected", "entry actual size exceeded")
                    if self._actual_total_bytes > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                        raise DocumentParseError("zip_bomb_detected", "total actual size exceeded")
                    if len(buf) > _ZIP_RATIO_MIN_BYTES:
                        ratio = len(buf) / max(info.compress_size, 1)
                        if ratio > MAX_ZIP_COMPRESSION_RATIO:
                            raise DocumentParseError("zip_bomb_detected", "actual ratio exceeded")
        except DocumentParseError:
            raise
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError):
            raise DocumentParseError("invalid_document") from None
        return bytes(buf)


def _parse_xml_safe(raw_xml: bytes, *, deadline: float | None = None) -> ET.Element:
    """Parse XML strictly forbidding DOCTYPE/ENTITY/external refs and bounding depth/nodes."""
    if not raw_xml or len(raw_xml) > MAX_XML_BYTES:
        raise DocumentParseError("xml_unsafe")
    if _XML_FORBIDDEN_DECL_RE.search(raw_xml):
        raise DocumentParseError("xml_unsafe")

    parser = expat.ParserCreate(namespace_separator="}")
    parser.buffer_text = True
    builder = ET.TreeBuilder()
    depth = 0
    node_count = 0
    char_count = 0

    def _forbid(*_args: Any) -> None:
        raise DocumentParseError("xml_unsafe")

    def _forbid_external(*_args: Any) -> int:
        raise DocumentParseError("xml_unsafe")

    def _qualify(name: str) -> str:
        return f"{{{name}" if "}" in name else name

    def _start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, node_count
        depth += 1
        node_count += 1
        if depth > MAX_XML_DEPTH or node_count > MAX_XML_NODES:
            raise DocumentParseError("xml_unsafe")
        if (node_count & 1023) == 0:
            _check_deadline(deadline)
        fixed_attrs = {_qualify(k): v for k, v in attrs.items()}
        builder.start(_qualify(name), fixed_attrs)

    def _end(name: str) -> None:
        nonlocal depth
        depth -= 1
        builder.end(_qualify(name))

    def _data(data: str) -> None:
        nonlocal char_count
        char_count += len(data)
        if char_count > MAX_XML_TEXT_CHARS:
            raise DocumentParseError("xml_unsafe")
        builder.data(data)

    parser.StartDoctypeDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.UnparsedEntityDeclHandler = _forbid
    parser.NotationDeclHandler = _forbid
    parser.ExternalEntityRefHandler = _forbid_external
    parser.StartElementHandler = _start
    parser.EndElementHandler = _end
    parser.CharacterDataHandler = _data

    try:
        step = 65_536
        total_len = len(raw_xml)
        for offset in range(0, total_len, step):
            _check_deadline(deadline)
            parser.Parse(raw_xml[offset : offset + step], offset + step >= total_len)
        root = builder.close()
    except DocumentParseError:
        raise
    except (expat.ExpatError, ValueError, TypeError):
        raise DocumentParseError("invalid_document") from None
    if root is None:
        raise DocumentParseError("invalid_document")
    return root


def _parse_plain_text(
    raw: bytes,
    *,
    max_chars: int,
    deadline: float | None = None,
) -> ParsedDocument:
    _check_deadline(deadline)
    if not raw or b"\x00" in raw[:8192]:
        raise DocumentParseError("binary_unsupported")
    text = ""
    encoding = ""
    for candidate in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(candidate, errors="strict")
            encoding = "utf-8" if candidate.startswith("utf-8") else candidate
            break
        except UnicodeDecodeError:
            continue
    if not encoding:
        raise DocumentParseError("encoding_unsupported")
    cleaned = _clean_extracted_text(text)
    excerpt, truncated = _excerpt_text(cleaned, max_chars)
    return ParsedDocument(
        content=excerpt,
        char_count=len(excerpt),
        byte_size=len(raw),
        encoding=encoding,
        format="text",
        truncated=truncated,
        pages=None,
    )
