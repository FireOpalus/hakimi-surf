"""TOCTOU-hardened outbox/inbox file exchange boundary for Hermes `hands` plugin.

Security invariants:
- Never touches `/opt/data` (Hermes secrets, config, SQLite) or `Antigravity_Memory`.
- Every path component below the configured exchange root is traversed via `dir_fd`
  with `O_NOFOLLOW | O_CLOEXEC` to block symlink escapes and path traversal.
- Outbox reads verify `S_ISREG(st_mode)`, `st_nlink == 1` (blocks hardlink escapes),
  extension allowlist, magic bytes / strict UTF-8, size caps, and secret-pattern scan.
- Inbox writes use `O_CREAT | O_EXCL | O_NOFOLLOW` with explicit `0o640` file / `0o750`
  directory permissions compatible with DX4600 POSIX ACLs (`u:1000` <-> `u:10001`).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import stat
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from .session_store import WORKSPACE_ROOT, detect_sensitive_goal

log = logging.getLogger("hakimi_plugin_hands")

WORKSPACE_OUTBOX_ROOT = f"{WORKSPACE_ROOT}/outbox"
WORKSPACE_INBOX_ROOT = f"{WORKSPACE_ROOT}/inbox"

MAX_OUTBOX_FILES = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_DOC_BYTES = 10 * 1024 * 1024
MAX_RUN_TOTAL_BYTES = 20 * 1024 * 1024

MAX_INBOX_FILES = 4
MAX_INBOX_FILE_BYTES = 10 * 1024 * 1024
MAX_INBOX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_INBOX_BATCH_BYTES = 20 * 1024 * 1024

ARTIFACT_TTL_SECONDS = 900.0
MAX_ARTIFACT_REGISTRY = 32
STAGING_TTL_SECONDS = 600.0
MAX_STAGING_BATCHES = 16
ORPHAN_INBOX_GRACE_SECONDS = 3600.0

_DIR_MODE = 0o750
_FILE_MODE = 0o640

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

ALLOWED_IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
ALLOWED_DOC_EXTS: frozenset[str] = frozenset(
    {
        ".pdf",
        ".md",
        ".txt",
        ".csv",
        ".tsv",
        ".json",
        ".html",
        ".xlsx",
        ".docx",
        ".pptx",
        ".zip",
    }
)
ALLOWED_INBOX_TEXT_EXTS: frozenset[str] = frozenset(
    {
        ".py",
        ".js",
        ".ts",
        ".yaml",
        ".yml",
        ".toml",
        ".xml",
        ".log",
        ".ini",
        ".cfg",
        ".sql",
        ".tex",
        ".rst",
    }
)
TEXT_SCAN_EXTS: frozenset[str] = frozenset(
    {
        ".md",
        ".txt",
        ".csv",
        ".tsv",
        ".json",
        ".html",
        *ALLOWED_INBOX_TEXT_EXTS,
    }
)
FORBIDDEN_EXTS: frozenset[str] = frozenset(
    {
        ".env",
        ".key",
        ".pem",
        ".p12",
        ".pfx",
        ".jks",
        ".crt",
        ".der",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".wal",
        ".shm",
        ".sh",
        ".bash",
        ".zsh",
        ".exe",
        ".bat",
        ".cmd",
        ".ps1",
        ".so",
        ".dylib",
        ".dll",
        ".bin",
        ".msi",
        ".dmg",
        ".app",
    }
)
FORBIDDEN_BASENAMES: frozenset[str] = frozenset(
    {
        ".env",
        "env",
        "auth.json",
        "config.yaml",
        "state.db",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "authorized_keys",
        "credentials",
        "secrets",
        "roaming-oauth.json",
    }
)

MIME_BY_EXT: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".html": "text/html",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".zip": "application/zip",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".ts": "text/typescript",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "application/toml",
    ".xml": "application/xml",
    ".log": "text/plain",
    ".ini": "text/plain",
    ".cfg": "text/plain",
    ".sql": "application/sql",
    ".tex": "application/x-tex",
    ".rst": "text/x-rst",
}

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,47}\Z")
_ARTIFACT_ID_RE = re.compile(r"^[a-f0-9]{16,64}\Z")
_SAFE_OUTBOX_NAME_RE = re.compile(
    r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9._\-\u4e00-\u9fff ]{0,119}\Z"
)
_UNSAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff ]+")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


class ExchangeError(Exception):
    """Constant-code exchange validation or I/O error."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def validate_exchange_segment(raw: str, *, field_name: str = "segment") -> str:
    """Validate a single non-traversing path segment (task_id, run dir, etc.)."""
    cleaned = str(raw or "").strip()
    if not cleaned or not _SEGMENT_RE.fullmatch(cleaned):
        raise ExchangeError("invalid_exchange_path", f"invalid {field_name}")
    return cleaned


def validate_batch_id(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned or not _BATCH_ID_RE.fullmatch(cleaned):
        raise ExchangeError("invalid_batch_id", "invalid staging batch_id")
    return cleaned


def _is_forbidden_name(lower_name: str, ext: str) -> bool:
    if not lower_name or lower_name.startswith(".") or ".." in lower_name:
        return True
    if lower_name in FORBIDDEN_BASENAMES or lower_name.startswith(".env"):
        return True
    if ext in FORBIDDEN_EXTS:
        return True
    if lower_name.endswith(".env") or ".env." in lower_name:
        return True
    return False


def validate_outbox_filename(name: str) -> tuple[str, str] | None:
    """Validate an outbox filename strictly; return `(name, lower_ext)` or `None`."""
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or "\x00" in name:
        return None
    if name != name.strip() or not _SAFE_OUTBOX_NAME_RE.fullmatch(name):
        return None
    lower = name.lower()
    ext = PurePosixPath(lower).suffix
    if _is_forbidden_name(lower, ext):
        return None
    if ext not in ALLOWED_IMAGE_EXTS and ext not in ALLOWED_DOC_EXTS:
        return None
    return name, ext


def sanitize_inbox_filename(
    raw: str, *, kind: Literal["file", "image"] = "file"
) -> tuple[str, str]:
    """Sanitize an Owner-uploaded attachment filename and enforce strict allowlist."""
    cleaned = _CTRL_RE.sub("", str(raw or "")).replace("\\", "/").strip()
    base = PurePosixPath(cleaned).name.strip()
    if not base or base in {".", ".."} or base.startswith("."):
        raise ExchangeError("invalid_filename", "empty or hidden filename")
    lower_orig = base.lower()
    orig_ext = PurePosixPath(lower_orig).suffix
    if _is_forbidden_name(lower_orig, orig_ext):
        raise ExchangeError("forbidden_file_type", "forbidden attachment name or extension")

    stem = PurePosixPath(base).stem
    safe_stem = _UNSAFE_FILENAME_CHARS_RE.sub("_", stem).strip(" ._")
    safe_stem = re.sub(r"\.{2,}", ".", safe_stem).strip(" ._")
    if not safe_stem:
        safe_stem = "attachment"
    safe_stem = safe_stem[:96]

    allowed_exts = (
        ALLOWED_IMAGE_EXTS
        if kind == "image"
        else (ALLOWED_IMAGE_EXTS | ALLOWED_DOC_EXTS | ALLOWED_INBOX_TEXT_EXTS)
    )
    if orig_ext not in allowed_exts:
        raise ExchangeError(
            "unsupported_file_type", f"unsupported extension {orig_ext or '(none)'}"
        )

    final_name = f"{safe_stem}{orig_ext}"
    if _is_forbidden_name(final_name.lower(), orig_ext):
        raise ExchangeError("forbidden_file_type", "forbidden attachment name")
    return final_name, orig_ext


def validate_file_magic_and_safety(
    ext: str,
    raw: bytes,
    *,
    allow_inbox_text: bool = False,
) -> tuple[Literal["image", "document"], str]:
    """Verify binary magic bytes or UTF-8 text safety (blocking secret leakage)."""
    if not raw:
        raise ExchangeError("empty_file", "file is empty")

    if ext in ALLOWED_IMAGE_EXTS:
        if ext == ".png" and raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image", "image/png"
        if ext in {".jpg", ".jpeg"} and raw.startswith(b"\xff\xd8\xff"):
            return "image", "image/jpeg"
        if ext == ".gif" and raw.startswith((b"GIF87a", b"GIF89a")):
            return "image", "image/gif"
        if ext == ".webp" and len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return "image", "image/webp"
        raise ExchangeError("invalid_file_magic", f"image magic mismatch for {ext}")

    if ext == ".pdf":
        if not raw.startswith(b"%PDF-"):
            raise ExchangeError("invalid_file_magic", "PDF magic mismatch")
        return "document", "application/pdf"

    if ext in {".zip", ".docx", ".xlsx", ".pptx"}:
        if not raw.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            raise ExchangeError("invalid_file_magic", f"ZIP/OOXML magic mismatch for {ext}")
        return "document", MIME_BY_EXT[ext]

    text_allowed = ALLOWED_DOC_EXTS & TEXT_SCAN_EXTS
    if allow_inbox_text:
        text_allowed = TEXT_SCAN_EXTS
    if ext in text_allowed:
        if b"\x00" in raw:
            raise ExchangeError("invalid_text_file", "binary NUL bytes in text file")
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ExchangeError("invalid_text_file", "non-UTF-8 text file") from exc
        leak_code = detect_sensitive_goal(decoded)
        if leak_code is not None:
            raise ExchangeError("sensitive_content_blocked", leak_code)
        return "document", MIME_BY_EXT.get(ext, "text/plain")

    raise ExchangeError("unsupported_file_type", f"disallowed extension {ext}")


def _open_root_dir_fd(root: Path) -> int:
    return os.open(os.fspath(root), os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)


def _chmod_fd_best_effort(fd: int, mode: int) -> None:
    if hasattr(os, "fchmod"):
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass


def _open_dir_chain(
    root: Path,
    rel_parts: Sequence[str],
    *,
    create: bool = False,
    dir_mode: int = _DIR_MODE,
) -> int:
    """Open `root/rel_parts...` component-by-component with `O_NOFOLLOW | O_DIRECTORY`."""
    cur_fd = _open_root_dir_fd(root)
    try:
        for part in rel_parts:
            if not part or "/" in part or "\\" in part or part in {".", ".."} or "\x00" in part:
                raise ExchangeError("invalid_exchange_path", "unsafe path component")
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                    dir_fd=cur_fd,
                )
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_mode, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(
                    part,
                    os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                    dir_fd=cur_fd,
                )
                _chmod_fd_best_effort(next_fd, dir_mode)
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def _read_regular_file_fd(
    parent_fd: int,
    name: str,
    *,
    max_bytes: int,
) -> tuple[bytes, os.stat_result]:
    """Open a regular non-symlink, single-link file via `dir_fd` and read bounded bytes."""
    fd = os.open(
        name,
        os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK,
        dir_fd=parent_fd,
    )
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ExchangeError("not_regular_file", "non-regular file rejected")
        if st.st_nlink != 1:
            raise ExchangeError("hardlink_rejected", "hardlinked file rejected")
        if st.st_size <= 0:
            raise ExchangeError("empty_file", "empty file rejected")
        if st.st_size > max_bytes:
            raise ExchangeError("file_too_large", "file exceeds size cap")

        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65_536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ExchangeError("file_too_large", "file grew beyond size cap")
            chunks.append(chunk)
        raw = b"".join(chunks)
        if not raw:
            raise ExchangeError("empty_file", "empty file rejected")
        return raw, st
    finally:
        os.close(fd)


def _write_regular_file_exclusive(
    parent_fd: int,
    name: str,
    raw: bytes,
    *,
    file_mode: int = _FILE_MODE,
) -> None:
    """Create and write a new file atomically with `O_CREAT | O_EXCL | O_NOFOLLOW`."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
    fd = os.open(name, flags, file_mode, dir_fd=parent_fd)
    try:
        view = memoryview(raw)
        written = 0
        while written < len(raw):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        _chmod_fd_best_effort(fd, file_mode)
    except Exception:
        os.close(fd)
        try:
            os.unlink(name, dir_fd=parent_fd)
        except OSError:
            pass
        raise
    os.close(fd)


def _safe_rmtree_fd(parent_fd: int, name: str, *, depth: int = 0) -> bool:
    """Recursively remove a subdirectory via `dir_fd` without following symlinks."""
    if depth > 4:
        return False
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        try:
            os.unlink(name, dir_fd=parent_fd)
            return True
        except OSError:
            return False

    try:
        sub_fd = os.open(
            name,
            os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
            dir_fd=parent_fd,
        )
    except OSError:
        return False
    try:
        for entry in os.listdir(sub_fd):
            try:
                est = os.stat(entry, dir_fd=sub_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(est.st_mode) and not stat.S_ISLNK(est.st_mode):
                _safe_rmtree_fd(sub_fd, entry, depth=depth + 1)
            else:
                try:
                    os.unlink(entry, dir_fd=sub_fd)
                except OSError:
                    pass
    finally:
        os.close(sub_fd)
    try:
        os.rmdir(name, dir_fd=parent_fd)
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class OutboxArtifact:
    """Validated Phase 1 deliverable artifact registered from Hermes outbox."""

    artifact_id: str
    task_id: str
    run_seq: int
    filename: str
    mime_type: str
    byte_size: int
    kind: Literal["image", "document"]
    sha256: str
    created_at: float

    def to_event_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "byte_size": self.byte_size,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class StagedAttachment:
    """Validated Phase 3 attachment staged in inbox prior to task dispatch."""

    filename: str
    kind: Literal["file", "image"]
    mime_type: str
    byte_size: int
    sha256: str


@dataclass
class _StagingBatch:
    batch_id: str
    created_at: float
    items: list[StagedAttachment] = field(default_factory=list)
    total_bytes: int = 0


class HandsExchange:
    """Safe Phase 1 outbox scanner/reader and Phase 3 inbox stager/cleaner."""

    def __init__(
        self,
        *,
        outbox_dir: str = "",
        inbox_dir: str = "",
        max_outbox_files: int = MAX_OUTBOX_FILES,
        max_image_bytes: int = MAX_IMAGE_BYTES,
        max_doc_bytes: int = MAX_DOC_BYTES,
        max_run_total_bytes: int = MAX_RUN_TOTAL_BYTES,
        max_inbox_files: int = MAX_INBOX_FILES,
        max_inbox_file_bytes: int = MAX_INBOX_FILE_BYTES,
        max_inbox_image_bytes: int = MAX_INBOX_IMAGE_BYTES,
        max_inbox_batch_bytes: int = MAX_INBOX_BATCH_BYTES,
        artifact_ttl_seconds: float = ARTIFACT_TTL_SECONDS,
        staging_ttl_seconds: float = STAGING_TTL_SECONDS,
    ) -> None:
        clean_out = str(outbox_dir or "").strip()
        clean_in = str(inbox_dir or "").strip()
        self._outbox_root: Path | None = Path(clean_out) if clean_out else None
        self._inbox_root: Path | None = Path(clean_in) if clean_in else None
        self.max_outbox_files = max(1, min(10, int(max_outbox_files)))
        self.max_image_bytes = max(1024, min(MAX_IMAGE_BYTES, int(max_image_bytes)))
        self.max_doc_bytes = max(1024, min(MAX_DOC_BYTES, int(max_doc_bytes)))
        self.max_run_total_bytes = max(self.max_doc_bytes, int(max_run_total_bytes))
        self.max_inbox_files = max(1, min(8, int(max_inbox_files)))
        self.max_inbox_file_bytes = max(1024, min(MAX_INBOX_FILE_BYTES, int(max_inbox_file_bytes)))
        self.max_inbox_image_bytes = max(
            1024, min(MAX_INBOX_IMAGE_BYTES, int(max_inbox_image_bytes))
        )
        self.max_inbox_batch_bytes = max(self.max_inbox_file_bytes, int(max_inbox_batch_bytes))
        self.artifact_ttl_seconds = max(30.0, float(artifact_ttl_seconds))
        self.staging_ttl_seconds = max(30.0, float(staging_ttl_seconds))

        self._artifacts: dict[str, OutboxArtifact] = {}
        self._staging_batches: dict[str, _StagingBatch] = {}

    @property
    def outbox_enabled(self) -> bool:
        return self._outbox_root is not None and self._outbox_root.is_dir()

    @property
    def inbox_enabled(self) -> bool:
        return self._inbox_root is not None and self._inbox_root.is_dir()

    def hermes_outbox_path(self, task_id: str, run_seq: int) -> str:
        safe_tid = validate_exchange_segment(task_id, field_name="task_id")
        seq = max(1, int(run_seq))
        return f"{WORKSPACE_OUTBOX_ROOT}/{safe_tid}/r{seq}"

    def hermes_inbox_path(self, task_id: str) -> str:
        safe_tid = validate_exchange_segment(task_id, field_name="task_id")
        return f"{WORKSPACE_INBOX_ROOT}/{safe_tid}"

    def _evict_expired_artifacts(self, now: float) -> None:
        expired = [
            aid
            for aid, item in self._artifacts.items()
            if (now - item.created_at) > self.artifact_ttl_seconds
        ]
        for aid in expired:
            self._artifacts.pop(aid, None)
        if len(self._artifacts) > MAX_ARTIFACT_REGISTRY:
            oldest = sorted(self._artifacts.values(), key=lambda a: a.created_at)
            for victim in oldest[: len(self._artifacts) - MAX_ARTIFACT_REGISTRY]:
                self._artifacts.pop(victim.artifact_id, None)

    def scan_outbox(
        self,
        task_id: str,
        run_seq: int,
        *,
        now: float | None = None,
    ) -> list[OutboxArtifact]:
        """Scan `<outbox_root>/<task_id>/r<run_seq>/` and register up to `max_outbox_files`."""
        ts = time.time() if now is None else float(now)
        self._evict_expired_artifacts(ts)
        if not self.outbox_enabled or self._outbox_root is None:
            return []

        safe_tid = validate_exchange_segment(task_id, field_name="task_id")
        run_dir = f"r{max(1, int(run_seq))}"
        try:
            dir_fd = _open_dir_chain(self._outbox_root, (safe_tid, run_dir), create=False)
        except OSError:
            return []

        candidates: list[tuple[float, str, str, int]] = []
        registered: list[OutboxArtifact] = []
        total_bytes = 0
        try:
            entries = sorted(os.listdir(dir_fd))[:64]
            for entry in entries:
                validated = validate_outbox_filename(entry)
                if validated is None:
                    log.info(
                        "event=hands_outbox_skip task_id=%s reason=invalid_name",
                        safe_tid,
                    )
                    continue
                fname, ext = validated
                per_file_cap = (
                    self.max_image_bytes if ext in ALLOWED_IMAGE_EXTS else self.max_doc_bytes
                )
                try:
                    st = os.lstat(fname, dir_fd=dir_fd)
                except OSError as exc:
                    log.info(
                        "event=hands_outbox_skip task_id=%s reason=io_%s",
                        safe_tid,
                        exc.errno or "err",
                    )
                    continue
                if not stat.S_ISREG(st.st_mode):
                    log.info(
                        "event=hands_outbox_skip task_id=%s reason=non_regular_file",
                        safe_tid,
                    )
                    continue
                if st.st_size <= 0:
                    log.info(
                        "event=hands_outbox_skip task_id=%s reason=empty_file",
                        safe_tid,
                    )
                    continue
                if st.st_size > per_file_cap:
                    log.info(
                        "event=hands_outbox_skip task_id=%s reason=file_too_large",
                        safe_tid,
                    )
                    continue
                candidates.append((float(st.st_mtime), fname, ext, per_file_cap))

            candidates.sort(key=lambda item: (item[0], item[1]))
            for _mtime, fname, ext, per_file_cap in candidates:
                if len(registered) >= self.max_outbox_files:
                    break
                try:
                    raw, _st = _read_regular_file_fd(dir_fd, fname, max_bytes=per_file_cap)
                    kind, mime = validate_file_magic_and_safety(ext, raw, allow_inbox_text=False)
                except ExchangeError as exc:
                    log.info(
                        "event=hands_outbox_skip task_id=%s reason=%s",
                        safe_tid,
                        exc.code,
                    )
                    continue
                except OSError as exc:
                    log.info(
                        "event=hands_outbox_skip task_id=%s reason=io_%s",
                        safe_tid,
                        exc.errno or "err",
                    )
                    continue
                if total_bytes + len(raw) > self.max_run_total_bytes:
                    log.info("event=hands_outbox_skip task_id=%s reason=run_total_cap", safe_tid)
                    continue
                aid = uuid.uuid4().hex
                digest = hashlib.sha256(raw).hexdigest()
                art = OutboxArtifact(
                    artifact_id=aid,
                    task_id=safe_tid,
                    run_seq=max(1, int(run_seq)),
                    filename=fname,
                    mime_type=mime,
                    byte_size=len(raw),
                    kind=kind,
                    sha256=digest,
                    created_at=ts,
                )
                self._artifacts[aid] = art
                registered.append(art)
                total_bytes += len(raw)
        finally:
            os.close(dir_fd)

        self._evict_expired_artifacts(ts)
        return registered

    def read_artifact(
        self,
        artifact_id: str,
        *,
        now: float | None = None,
    ) -> tuple[OutboxArtifact, bytes]:
        """Re-open and verify a registered outbox artifact by opaque `artifact_id`."""
        ts = time.time() if now is None else float(now)
        self._evict_expired_artifacts(ts)
        if not self.outbox_enabled or self._outbox_root is None:
            raise ExchangeError("outbox_disabled", "outbox is not configured")
        clean_id = str(artifact_id or "").strip().lower()
        if not _ARTIFACT_ID_RE.fullmatch(clean_id):
            raise ExchangeError("artifact_not_found", "invalid artifact_id")
        art = self._artifacts.get(clean_id)
        if art is None:
            raise ExchangeError("artifact_not_found", "artifact expired or unknown")

        ext = PurePosixPath(art.filename.lower()).suffix
        per_file_cap = self.max_image_bytes if art.kind == "image" else self.max_doc_bytes
        try:
            dir_fd = _open_dir_chain(
                self._outbox_root, (art.task_id, f"r{art.run_seq}"), create=False
            )
        except OSError as exc:
            self._artifacts.pop(clean_id, None)
            raise ExchangeError("artifact_not_found", "artifact directory unavailable") from exc
        try:
            raw, _ = _read_regular_file_fd(dir_fd, art.filename, max_bytes=per_file_cap)
        except FileNotFoundError as exc:
            self._artifacts.pop(clean_id, None)
            raise ExchangeError("artifact_not_found", "artifact file missing") from exc
        except OSError as exc:
            raise ExchangeError("artifact_read_failed", "failed to read artifact") from exc
        finally:
            os.close(dir_fd)

        validate_file_magic_and_safety(ext, raw, allow_inbox_text=False)
        if len(raw) != art.byte_size or hashlib.sha256(raw).hexdigest() != art.sha256:
            self._artifacts.pop(clean_id, None)
            raise ExchangeError("artifact_modified", "artifact digest mismatch")
        return art, raw

    def stage_inbox_attachment(
        self,
        *,
        batch_id: str,
        filename: str,
        raw: bytes,
        mime_type: str = "",
        kind: str = "file",
        index: int = 0,
        now: float | None = None,
    ) -> StagedAttachment:
        """Validate and atomically stage one Owner attachment into `_staging/<batch_id>`."""
        ts = time.time() if now is None else float(now)
        self._prune_expired_staging(ts)
        if not self.inbox_enabled or self._inbox_root is None:
            raise ExchangeError("inbox_disabled", "inbox exchange directory is not configured")

        clean_batch = validate_batch_id(batch_id)
        if kind not in {"file", "image"}:
            raise ExchangeError("invalid_attachment_kind", "kind must be file or image")
        norm_kind: Literal["file", "image"] = "image" if kind == "image" else "file"
        if isinstance(index, bool) or not isinstance(index, int) or not (0 <= index <= 15):
            raise ExchangeError("invalid_attachment_index", "index out of range")
        if not isinstance(raw, (bytes, bytearray)):
            raise ExchangeError("invalid_attachment_payload", "missing raw bytes")
        data = bytes(raw)
        if not data:
            raise ExchangeError("empty_file", "attachment is empty")

        per_file_cap = (
            self.max_inbox_image_bytes if norm_kind == "image" else self.max_inbox_file_bytes
        )
        if len(data) > per_file_cap:
            raise ExchangeError("file_too_large", "attachment exceeds per-file limit")

        safe_name, ext = sanitize_inbox_filename(filename, kind=norm_kind)
        detected_kind, detected_mime = validate_file_magic_and_safety(
            ext, data, allow_inbox_text=True
        )
        if norm_kind == "image" and detected_kind != "image":
            raise ExchangeError("invalid_file_magic", "expected image magic")

        batch = self._staging_batches.get(clean_batch)
        if batch is None:
            if len(self._staging_batches) >= MAX_STAGING_BATCHES:
                raise ExchangeError("staging_backpressure", "too many staged batches")
            batch = _StagingBatch(batch_id=clean_batch, created_at=ts)
            self._staging_batches[clean_batch] = batch

        if len(batch.items) >= self.max_inbox_files:
            raise ExchangeError("too_many_attachments", "batch attachment count limit reached")
        if batch.total_bytes + len(data) > self.max_inbox_batch_bytes:
            raise ExchangeError("batch_too_large", "batch total byte limit reached")

        existing_names = {item.filename for item in batch.items}
        final_name = safe_name
        if final_name in existing_names:
            stem = PurePosixPath(safe_name).stem[:88]
            final_name = f"{index}_{stem}{ext}"
            suffix = 1
            while final_name in existing_names:
                final_name = f"{index}_{suffix}_{stem[:82]}{ext}"
                suffix += 1

        dir_fd = _open_dir_chain(
            self._inbox_root, ("_staging", clean_batch), create=True, dir_mode=_DIR_MODE
        )
        try:
            _write_regular_file_exclusive(dir_fd, final_name, data, file_mode=_FILE_MODE)
        except FileExistsError:
            stem = PurePosixPath(safe_name).stem[:80]
            final_name = f"{index}_{uuid.uuid4().hex[:6]}_{stem}{ext}"
            _write_regular_file_exclusive(dir_fd, final_name, data, file_mode=_FILE_MODE)
        finally:
            os.close(dir_fd)

        eff_mime = (
            detected_mime
            if detected_mime
            else (str(mime_type or "").strip()[:96] or "application/octet-stream")
        )
        staged = StagedAttachment(
            filename=final_name,
            kind=norm_kind,
            mime_type=eff_mime,
            byte_size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        batch.items.append(staged)
        batch.total_bytes += len(data)
        batch.created_at = ts
        return staged

    def bind_staging_to_task(
        self,
        batch_id: str,
        task_id: str,
        *,
        expected_count: int | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Bind the entire batch or return no files, preserving prior turns' attachments."""
        ts = time.time() if now is None else float(now)
        self._prune_expired_staging(ts)
        if not self.inbox_enabled or self._inbox_root is None:
            return []
        try:
            clean_batch = validate_batch_id(batch_id)
            safe_tid = validate_exchange_segment(task_id, field_name="task_id")
        except ExchangeError:
            return []

        batch = self._staging_batches.pop(clean_batch, None)
        if batch is None or not batch.items:
            return []

        try:
            src_fd = _open_dir_chain(self._inbox_root, ("_staging", clean_batch), create=False)
        except OSError:
            return []

        dst_fd: int | None = None
        bound: list[dict[str, Any]] = []
        try:
            if expected_count is not None and len(batch.items) != expected_count:
                return []
            dst_fd = _open_dir_chain(self._inbox_root, (safe_tid,), create=True, dir_mode=_DIR_MODE)
            for item in batch.items:
                per_cap = (
                    self.max_inbox_image_bytes
                    if item.kind == "image"
                    else self.max_inbox_file_bytes
                )
                # Bind the verified bytes themselves. A rename would resolve the staging
                # name again and could replace a previous turn's file at the destination.
                raw, _ = _read_regular_file_fd(
                    src_fd, item.filename, max_bytes=min(per_cap, item.byte_size)
                )
                if len(raw) != item.byte_size or hashlib.sha256(raw).hexdigest() != item.sha256:
                    raise ExchangeError("invalid_attachment_payload")
                dst_name = item.filename
                try:
                    _write_regular_file_exclusive(dst_fd, dst_name, raw)
                except FileExistsError:
                    stem = PurePosixPath(item.filename).stem[:80]
                    ext = PurePosixPath(item.filename).suffix
                    dst_name = f"{uuid.uuid4().hex[:6]}_{stem}{ext}"
                    _write_regular_file_exclusive(dst_fd, dst_name, raw)
                bound.append(
                    {
                        "filename": dst_name,
                        "hermes_path": f"{WORKSPACE_INBOX_ROOT}/{safe_tid}/{dst_name}",
                        "kind": item.kind,
                        "mime_type": item.mime_type,
                        "byte_size": item.byte_size,
                    }
                )
        except (OSError, ExchangeError) as exc:
            log.warning(
                "event=hands_inbox_bind_failed task_id=%s reason=%s", safe_tid, type(exc).__name__
            )
            if dst_fd is not None:
                # Use the actual collision-resolved names, never the original filenames.
                for entry in bound:
                    with contextlib.suppress(OSError):
                        os.unlink(entry["filename"], dir_fd=dst_fd)
            return []
        finally:
            os.close(src_fd)
            if dst_fd is not None:
                os.close(dst_fd)
            self._remove_staging_dir(clean_batch)
        return bound

    def _remove_staging_dir(self, batch_id: str) -> None:
        if not self.inbox_enabled or self._inbox_root is None:
            return
        try:
            staging_fd = _open_dir_chain(self._inbox_root, ("_staging",), create=False)
        except OSError:
            return
        try:
            _safe_rmtree_fd(staging_fd, batch_id)
        finally:
            os.close(staging_fd)

    def cleanup_task_inbox(self, task_id: str) -> bool:
        """Safely delete `<inbox_root>/<task_id>/` without following symlinks."""
        if not self.inbox_enabled or self._inbox_root is None:
            return False
        try:
            safe_tid = validate_exchange_segment(task_id, field_name="task_id")
        except ExchangeError:
            return False
        try:
            root_fd = _open_root_dir_fd(self._inbox_root)
        except OSError:
            return False
        try:
            return _safe_rmtree_fd(root_fd, safe_tid)
        finally:
            os.close(root_fd)

    def _prune_expired_staging(self, now: float) -> int:
        removed = 0
        for bid, batch in list(self._staging_batches.items()):
            if (now - batch.created_at) > self.staging_ttl_seconds:
                self._staging_batches.pop(bid, None)
                self._remove_staging_dir(bid)
                removed += 1

        if not self.inbox_enabled or self._inbox_root is None:
            return removed
        try:
            staging_fd = _open_dir_chain(self._inbox_root, ("_staging",), create=False)
        except OSError:
            return removed
        try:
            for entry in os.listdir(staging_fd):
                if entry in self._staging_batches:
                    continue
                try:
                    st = os.stat(entry, dir_fd=staging_fd, follow_symlinks=False)
                except OSError:
                    continue
                if (now - st.st_mtime) > self.staging_ttl_seconds:
                    if _safe_rmtree_fd(staging_fd, entry):
                        removed += 1
        finally:
            os.close(staging_fd)
        return removed

    def prune_expired(
        self,
        *,
        now: float | None = None,
        active_task_ids: set[str] | None = None,
    ) -> int:
        """Evict expired artifacts, unconsumed staging batches, and orphaned task inboxes."""
        ts = time.time() if now is None else float(now)
        self._evict_expired_artifacts(ts)
        removed = self._prune_expired_staging(ts)

        if active_task_ids is None or not self.inbox_enabled or self._inbox_root is None:
            return removed
        try:
            root_fd = _open_root_dir_fd(self._inbox_root)
        except OSError:
            return removed
        try:
            for entry in os.listdir(root_fd):
                if entry == "_staging" or entry in active_task_ids:
                    continue
                try:
                    st = os.stat(entry, dir_fd=root_fd, follow_symlinks=False)
                except OSError:
                    continue
                if (ts - st.st_mtime) > ORPHAN_INBOX_GRACE_SECONDS:
                    if _safe_rmtree_fd(root_fd, entry):
                        removed += 1
        finally:
            os.close(root_fd)
        return removed
