"""Bounded bidirectional chunked blob transfer buffer for remote plugin clients."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .models import PluginRpcError
from .protocol import (
    BLOB_FIELD,
    BLOB_HARD_MAX_BYTES,
    BLOB_TRANSFER_ID_RE,
    BLOB_TRANSFER_TTL_SECONDS,
    MAX_BUFFERED_BLOB_BYTES_PER_PLUGIN,
    MAX_CONCURRENT_BLOBS_PER_PLUGIN,
    SHA256_HEX_RE,
    BlobResult,
    compute_chunk_raw_bytes,
    compute_inline_max_bytes,
    decode_blob_chunk,
    encode_blob_chunk,
    sanitize_blob_meta_str,
    sha256_hex,
    validate_blob_descriptor,
)


@dataclass
class _InboundBlobTransfer:
    transfer_id: str
    expected_bytes: int
    total_chunks: int
    sha256: str
    mime_type: str
    filename: str
    updated_at: float
    buffer: bytearray = field(default_factory=bytearray)
    data: bytes = b""
    next_seq: int = 0
    complete: bool = False
    hasher: Any = field(default_factory=hashlib.sha256)

    @property
    def buffered_bytes(self) -> int:
        return len(self.data) if self.complete else self.expected_bytes


@dataclass
class _OutboundBlobEntry:
    blob_id: str
    data: bytes
    sha256: str
    chunk_size: int
    total_chunks: int
    mime_type: str
    filename: str
    updated_at: float
    served_seqs: set[int] = field(default_factory=set)


class PluginBlobStore:
    """In-memory bounded store for chunked/inline plugin RPC blob transfers."""

    def __init__(self, *, max_frame_bytes: int, max_blob_bytes: int) -> None:
        self.max_frame_bytes = max_frame_bytes
        self.max_blob_bytes = max_blob_bytes
        self.inbound: dict[str, _InboundBlobTransfer] = {}
        self.outbound: dict[str, _OutboundBlobEntry] = {}

    def clear(self) -> None:
        self.inbound.clear()
        self.outbound.clear()

    def evict_expired(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        for tid in [
            k
            for k, entry in self.inbound.items()
            if (ts - entry.updated_at) > BLOB_TRANSFER_TTL_SECONDS
        ]:
            self.inbound.pop(tid, None)
        for bid in [
            k
            for k, entry in self.outbound.items()
            if (ts - entry.updated_at) > BLOB_TRANSFER_TTL_SECONDS
        ]:
            self.outbound.pop(bid, None)

    def total_buffered_bytes(self) -> int:
        inbound = sum(entry.buffered_bytes for entry in self.inbound.values())
        outbound = sum(len(entry.data) for entry in self.outbound.values())
        return inbound + outbound

    def buffer_limit(self) -> int:
        if self.max_blob_bytes <= 0:
            return 0
        return max(self.max_blob_bytes, MAX_BUFFERED_BLOB_BYTES_PER_PLUGIN)

    def handle_put(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.max_blob_bytes <= 0:
            raise PluginRpcError("plugin_blob_disabled")
        now = time.monotonic()
        self.evict_expired(now)

        transfer_id = params.get("transfer_id")
        if not isinstance(transfer_id, str) or not BLOB_TRANSFER_ID_RE.fullmatch(transfer_id):
            raise PluginRpcError("plugin_blob_invalid")
        seq = params.get("seq")
        total_chunks = params.get("total_chunks")
        total_bytes = params.get("total_bytes")
        digest = params.get("sha256")
        if (
            isinstance(seq, bool)
            or not isinstance(seq, int)
            or seq < 0
            or isinstance(total_chunks, bool)
            or not isinstance(total_chunks, int)
            or total_chunks < 1
            or seq >= total_chunks
            or isinstance(total_bytes, bool)
            or not isinstance(total_bytes, int)
            or total_bytes < 0
            or not isinstance(digest, str)
            or not SHA256_HEX_RE.fullmatch(digest)
        ):
            raise PluginRpcError("plugin_blob_invalid")
        if total_bytes > self.max_blob_bytes or total_bytes > BLOB_HARD_MAX_BYTES:
            raise PluginRpcError("plugin_blob_too_large")
        max_allowed_chunks = max(2, (max(total_bytes, 1) + 4095) // 4096 + 2)
        if total_chunks > max_allowed_chunks:
            raise PluginRpcError("plugin_blob_invalid")

        chunk_cap = compute_chunk_raw_bytes(self.max_frame_bytes)
        try:
            chunk = decode_blob_chunk(params.get("data_b64"), max_raw_bytes=chunk_cap)
        except ValueError as exc:
            raise PluginRpcError(
                "plugin_blob_too_large" if str(exc) == "blob_too_large" else "plugin_blob_invalid"
            ) from None

        if seq == 0:
            if transfer_id in self.inbound:
                raise PluginRpcError("plugin_blob_invalid")
            if (
                len(self.inbound) >= MAX_CONCURRENT_BLOBS_PER_PLUGIN
                or self.total_buffered_bytes() + total_bytes > self.buffer_limit()
            ):
                raise PluginRpcError("plugin_blob_backpressure")
            transfer = _InboundBlobTransfer(
                transfer_id=transfer_id,
                expected_bytes=total_bytes,
                total_chunks=total_chunks,
                sha256=digest,
                mime_type=sanitize_blob_meta_str(
                    params.get("mime_type"), max_len=96, default="application/octet-stream"
                ),
                filename=sanitize_blob_meta_str(
                    params.get("filename"), max_len=160, default="", is_filename=True
                ),
                updated_at=now,
            )
            self.inbound[transfer_id] = transfer
        else:
            transfer = self.inbound.get(transfer_id)
            if (
                transfer is None
                or transfer.complete
                or seq != transfer.next_seq
                or total_chunks != transfer.total_chunks
                or total_bytes != transfer.expected_bytes
                or digest != transfer.sha256
            ):
                raise PluginRpcError("plugin_blob_invalid")

        if len(transfer.buffer) + len(chunk) > transfer.expected_bytes:
            self.inbound.pop(transfer_id, None)
            raise PluginRpcError("plugin_blob_too_large")

        transfer.buffer.extend(chunk)
        transfer.hasher.update(chunk)
        transfer.next_seq += 1
        transfer.updated_at = now

        if transfer.next_seq == transfer.total_chunks:
            if (
                len(transfer.buffer) != transfer.expected_bytes
                or transfer.hasher.hexdigest() != transfer.sha256
            ):
                self.inbound.pop(transfer_id, None)
                raise PluginRpcError("plugin_blob_corrupt")
            transfer.data = bytes(transfer.buffer)
            transfer.buffer.clear()
            transfer.complete = True

        return {"transfer_id": transfer_id, "seq": seq, "complete": transfer.complete}

    def handle_get(self, params: dict[str, Any]) -> dict[str, Any]:
        now = time.monotonic()
        self.evict_expired(now)
        blob_id = params.get("blob_id")
        seq = params.get("seq")
        if (
            not isinstance(blob_id, str)
            or not BLOB_TRANSFER_ID_RE.fullmatch(blob_id)
            or isinstance(seq, bool)
            or not isinstance(seq, int)
            or seq < 0
        ):
            raise PluginRpcError("plugin_blob_invalid")
        entry = self.outbound.get(blob_id)
        if entry is None:
            raise PluginRpcError("plugin_blob_not_found")
        if seq >= entry.total_chunks:
            raise PluginRpcError("plugin_blob_invalid")
        start = seq * entry.chunk_size
        end = min(len(entry.data), start + entry.chunk_size)
        chunk = entry.data[start:end]
        entry.updated_at = now
        entry.served_seqs.add(seq)
        done = len(entry.served_seqs) >= entry.total_chunks or seq == entry.total_chunks - 1
        if done:
            self.outbound.pop(blob_id, None)
        return {
            "blob_id": blob_id,
            "seq": seq,
            "total_chunks": entry.total_chunks,
            "data_b64": encode_blob_chunk(chunk),
            "done": done,
        }

    def handle_release(self, params: dict[str, Any]) -> dict[str, Any]:
        released = False
        tid = params.get("transfer_id")
        if isinstance(tid, str) and tid in self.inbound:
            self.inbound.pop(tid, None)
            released = True
        bid = params.get("blob_id")
        if isinstance(bid, str) and bid in self.outbound:
            self.outbound.pop(bid, None)
            released = True
        return {"released": released}

    def resolve_inbound(self, params: dict[str, Any]) -> None:
        if BLOB_FIELD not in params:
            return
        raw_desc = params.pop(BLOB_FIELD)
        if self.max_blob_bytes <= 0:
            raise PluginRpcError("plugin_blob_disabled")
        self.evict_expired()
        try:
            desc = validate_blob_descriptor(
                raw_desc, max_bytes=self.max_blob_bytes, id_field="transfer_id"
            )
        except ValueError as exc:
            raise PluginRpcError(
                "plugin_blob_too_large" if str(exc) == "blob_too_large" else "plugin_blob_invalid"
            ) from None

        if desc["encoding"] == "inline_b64":
            try:
                raw = decode_blob_chunk(desc["data_b64"], max_raw_bytes=self.max_blob_bytes)
            except ValueError as exc:
                raise PluginRpcError(
                    "plugin_blob_too_large"
                    if str(exc) == "blob_too_large"
                    else "plugin_blob_invalid"
                ) from None
            if len(raw) != desc["byte_size"] or sha256_hex(raw) != desc["sha256"]:
                raise PluginRpcError("plugin_blob_corrupt")
        else:
            transfer = self.inbound.pop(desc["transfer_id"], None)
            if (
                transfer is None
                or not transfer.complete
                or transfer.expected_bytes != desc["byte_size"]
                or transfer.sha256 != desc["sha256"]
            ):
                raise PluginRpcError("plugin_blob_corrupt")
            raw = transfer.data

        params["blob"] = raw
        params["blob_meta"] = {
            "byte_size": len(raw),
            "sha256": desc["sha256"],
            "mime_type": desc["mime_type"],
            "filename": desc["filename"],
        }

    def package_outbound(self, req_id: str, result: Any) -> tuple[Any, str | None]:
        if not isinstance(result, BlobResult):
            return ({} if result is None else result), None
        if not isinstance(result.blob, (bytes, bytearray)):
            raise PluginRpcError("plugin_blob_invalid")
        raw = bytes(result.blob)
        if len(raw) > self.max_blob_bytes or len(raw) > BLOB_HARD_MAX_BYTES:
            raise PluginRpcError("plugin_blob_too_large")

        out_data = {
            k: v
            for k, v in (result.data.items() if isinstance(result.data, dict) else ())
            if k != BLOB_FIELD
        }
        digest = sha256_hex(raw)
        mime_type = sanitize_blob_meta_str(
            result.mime_type, max_len=96, default="application/octet-stream"
        )
        filename = sanitize_blob_meta_str(
            result.filename, max_len=160, default="", is_filename=True
        )

        inline_cap = compute_inline_max_bytes(self.max_frame_bytes)
        if len(raw) <= inline_cap:
            candidate = dict(out_data)
            candidate[BLOB_FIELD] = {
                "encoding": "inline_b64",
                "data_b64": encode_blob_chunk(raw),
                "byte_size": len(raw),
                "sha256": digest,
                "mime_type": mime_type,
                "filename": filename,
            }
            encoded = json.dumps(
                {"type": "rpc.result", "id": req_id, "ok": True, "result": candidate},
                ensure_ascii=False,
                allow_nan=False,
            )
            if len(encoded.encode("utf-8")) <= self.max_frame_bytes:
                return candidate, None

        now = time.monotonic()
        self.evict_expired(now)
        if (
            self.max_blob_bytes <= 0
            or len(self.outbound) >= MAX_CONCURRENT_BLOBS_PER_PLUGIN
            or self.total_buffered_bytes() + len(raw) > self.buffer_limit()
        ):
            raise PluginRpcError("plugin_blob_backpressure")

        chunk_size = compute_chunk_raw_bytes(self.max_frame_bytes)
        total_chunks = max(1, (len(raw) + chunk_size - 1) // chunk_size)
        blob_id = uuid.uuid4().hex
        self.outbound[blob_id] = _OutboundBlobEntry(
            blob_id=blob_id,
            data=raw,
            sha256=digest,
            chunk_size=chunk_size,
            total_chunks=total_chunks,
            mime_type=mime_type,
            filename=filename,
            updated_at=now,
        )
        out_data[BLOB_FIELD] = {
            "encoding": "chunked",
            "blob_id": blob_id,
            "byte_size": len(raw),
            "sha256": digest,
            "chunk_size": chunk_size,
            "total_chunks": total_chunks,
            "mime_type": mime_type,
            "filename": filename,
        }
        return out_data, blob_id
