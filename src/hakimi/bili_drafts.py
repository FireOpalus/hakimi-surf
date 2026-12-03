"""Encrypted Bilibili dynamic draft store and kernel-only approved publisher.

Drafts are stored encrypted at rest via `Store.vault` (`bili-dyn-draft:<id>`).
Publishing is strictly restricted to kernel-verified Admin API or Owner private
commands — remote plugins can ONLY submit `pending_approval` drafts via the
domain bridge and can never invoke `approve_and_publish`.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import logging
import re
import time
import uuid
import warnings
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps

from hakimi_plugin_sdk.bili_common import RISK_CODES

from .media import ModelImage
from .security import CREDENTIAL_RE, Rejected, clean_text, configured_secrets, safe_output
from .sqlite_ddl import exec_ddl_statements
from .work_usage import model_work

log = logging.getLogger("hakimi")

MAX_PENDING_DRAFTS = 20
MAX_DRAFT_TEXT_CHARS = 500
MAX_DRAFT_IMAGES = 4
MAX_DRAFT_IMAGE_BYTES = 512 * 1024
MAX_DRAFT_INPUT_IMAGE_BYTES = 5 * 1024 * 1024
MAX_DRAFT_IMAGE_PIXELS = 16_000_000
MAX_TOPIC_HINT_CHARS = 80
MAX_SOURCE_REF_CHARS = 128
MAX_REJECT_REASON_CHARS = 200

DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}\Z")
_SOURCE_RE = re.compile(r"^[a-z0-9_.-]{1,32}\Z")
_ERROR_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,64}\Z")
_BFS_IMAGE_URL_RE = re.compile(
    r"^https://(?:[a-z0-9-]+\.hdslb\.com|archive\.biliimg\.com)/bfs/[A-Za-z0-9_./%-]+\Z"
)
_DATA_URI_PREFIX_RE = re.compile(r"^data:image/[a-z0-9.+-]+;base64,", re.IGNORECASE)

VALID_DRAFT_STATUSES = frozenset(
    {
        "pending_approval",
        "approved_publishing",
        "published",
        "publish_uncertain",
        "rejected",
        "failed",
    }
)
VALID_APPROVERS = frozenset({"admin", "owner_private"})
_UNCERTAIN_DISPATCH_ERRORS = frozenset(
    {
        "node_rpc_timeout",
        "node_disconnected",
        "node_invalid_response",
    }
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS bili_dynamic_drafts (
  id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  source TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  published_at REAL,
  dyn_id_str TEXT,
  error_code TEXT,
  payload BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bili_dynamic_drafts_status_created
  ON bili_dynamic_drafts(status, created_at DESC);
"""

__all__ = [
    "DRAFT_ID_RE",
    "MAX_DRAFT_IMAGES",
    "MAX_DRAFT_IMAGE_BYTES",
    "MAX_DRAFT_TEXT_CHARS",
    "MAX_PENDING_DRAFTS",
    "SCHEMA",
    "VALID_APPROVERS",
    "VALID_DRAFT_STATUSES",
    "BiliDraftStore",
    "sanitize_draft_image",
]


def _sanitize_error_code(raw: Any, *, default: str = "publish_failed") -> str:
    cleaned = str(raw or "").strip().lower()
    return cleaned if _ERROR_CODE_RE.fullmatch(cleaned) else default


def _sanitize_source(raw: Any) -> str:
    cleaned = str(raw or "admin").strip().lower()
    return cleaned if _SOURCE_RE.fullmatch(cleaned) else "plugin"


def _encode_rgb_jpeg(image: Image.Image, *, quality: int) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def sanitize_draft_image(raw: bytes) -> dict[str, Any]:
    """Decode and re-encode an untrusted image as stripped RGB JPEG <= 512 KiB."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise Rejected("bili_draft_image_invalid")
    data = bytes(raw)
    if len(data) > MAX_DRAFT_INPUT_IMAGE_BYTES:
        raise Rejected("bili_draft_image_too_large")

    old_limit = Image.MAX_IMAGE_PIXELS
    try:
        Image.MAX_IMAGE_PIXELS = MAX_DRAFT_IMAGE_PIXELS
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as source:
                if source.format not in {"JPEG", "PNG", "WEBP", "GIF"}:
                    raise Rejected("bili_draft_image_format")
                if not (0 < source.width * source.height <= MAX_DRAFT_IMAGE_PIXELS):
                    raise Rejected("bili_draft_image_dimensions")
                source.seek(0)
                source.load()
                oriented = ImageOps.exif_transpose(source)
                has_alpha = oriented.mode in {"RGBA", "LA", "PA"} or (
                    "transparency" in oriented.info
                )
                if has_alpha:
                    rgba = oriented.convert("RGBA")
                    rgb = Image.new("RGB", rgba.size, (255, 255, 255))
                    rgb.paste(rgba, mask=rgba.getchannel("A"))
                else:
                    rgb = oriented.convert("RGB")
                # Rebuild a clean RGB buffer to guarantee all metadata/EXIF/ICC is stripped.
                clean_rgb = Image.frombytes("RGB", rgb.size, rgb.tobytes())
    except Rejected:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise Rejected("bili_draft_image_dimensions") from None
    except (OSError, ValueError):
        raise Rejected("bili_draft_image_invalid") from None
    finally:
        Image.MAX_IMAGE_PIXELS = old_limit

    candidates: tuple[tuple[int | None, tuple[int, ...]], ...] = (
        (None, (85, 76, 66, 54)),
        (1920, (80, 68, 56)),
        (1280, (75, 62, 50)),
        (960, (70, 55, 45)),
    )
    for max_edge, qualities in candidates:
        working = clean_rgb
        if max_edge is not None and max(clean_rgb.size) > max_edge:
            working = clean_rgb.copy()
            working.thumbnail((max_edge, max_edge))
        for quality in qualities:
            jpeg_bytes = _encode_rgb_jpeg(working, quality=quality)
            if len(jpeg_bytes) <= MAX_DRAFT_IMAGE_BYTES:
                w, h = working.size
                return {
                    "mime_type": "image/jpeg",
                    "data_b64": base64.b64encode(jpeg_bytes).decode("ascii"),
                    "width": int(w),
                    "height": int(h),
                }
    raise Rejected("bili_draft_image_too_large")


def _decode_b64_image_bytes(raw_item: Any) -> bytes:
    if isinstance(raw_item, (bytes, bytearray)):
        if len(raw_item) > MAX_DRAFT_INPUT_IMAGE_BYTES:
            raise Rejected("bili_draft_image_too_large")
        return bytes(raw_item)
    if not isinstance(raw_item, dict):
        raise Rejected("bili_draft_image_invalid")
    raw_b64 = raw_item.get("data_b64")
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        raise Rejected("bili_draft_image_invalid")
    cleaned_b64 = _DATA_URI_PREFIX_RE.sub("", raw_b64.strip())
    max_b64_len = 4 * ((MAX_DRAFT_INPUT_IMAGE_BYTES + 2) // 3) + 64
    if len(cleaned_b64) > max_b64_len:
        raise Rejected("bili_draft_image_too_large")
    try:
        decoded = base64.b64decode(cleaned_b64, validate=True)
    except (ValueError, binascii.Error):
        raise Rejected("bili_draft_image_invalid") from None
    if not decoded:
        raise Rejected("bili_draft_image_invalid")
    if len(decoded) > MAX_DRAFT_INPUT_IMAGE_BYTES:
        raise Rejected("bili_draft_image_too_large")
    return decoded


class BiliDraftStore:
    """Encrypted SQLite store and kernel-only publisher for Bilibili dynamic drafts."""

    def __init__(
        self,
        service: Any,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.svc = service
        self.s = service.s
        self.store = service.store
        self.clock = clock
        self.zone = ZoneInfo(getattr(self.s, "bot_timezone", "Asia/Shanghai"))
        self._init_lock = asyncio.Lock()
        self._publish_lock = asyncio.Lock()
        self.initialized = False

    async def initialize(self) -> None:
        if self.initialized:
            return
        async with self._init_lock:
            if self.initialized:
                return
            now = self.clock()
            async with self.store.transaction():
                await exec_ddl_statements(self.store.db, SCHEMA)
                # Never auto-retry an in-flight publish after restart; mark uncertain.
                await self.store.db.execute(
                    "UPDATE bili_dynamic_drafts "
                    "SET status='publish_uncertain', error_code='interrupted', updated_at=? "
                    "WHERE status='approved_publishing'",
                    (now,),
                )
            self.initialized = True

    async def close(self) -> None:
        return None

    def _all_secrets(self) -> list[str]:
        svc_secrets = getattr(self.svc, "secrets", None)
        base = list(svc_secrets) if isinstance(svc_secrets, list) else []
        for item in configured_secrets(self.s):
            if item and item not in base:
                base.append(item)
        return base

    @staticmethod
    def _vault_context(draft_id: str) -> str:
        return "bili-dyn-draft:" + draft_id

    def _serialize_row(self, row: Any, data: dict[str, Any]) -> dict[str, Any]:
        images = data.get("images")
        image_count = len(images) if isinstance(images, list) else 0
        out: dict[str, Any] = {
            "id": str(row["id"]),
            "status": str(row["status"]),
            "source": str(row["source"]),
            "text": str(data.get("text") or ""),
            "topic_hint": str(data.get("topic_hint") or ""),
            "source_ref": str(data.get("source_ref") or ""),
            "image_count": image_count,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "published_at": (
                float(row["published_at"]) if row["published_at"] is not None else None
            ),
            "dyn_id_str": str(row["dyn_id_str"]) if row["dyn_id_str"] is not None else None,
            "error_code": str(row["error_code"]) if row["error_code"] is not None else None,
        }
        reject_reason = data.get("reject_reason")
        if isinstance(reject_reason, str) and reject_reason:
            out["reject_reason"] = reject_reason
        return out

    def _open_payload(self, draft_id: str, blob: bytes) -> dict[str, Any]:
        opened = self.store.vault.open(self._vault_context(draft_id), blob)
        if not isinstance(opened, dict):
            raise Rejected("bili_draft_corrupt")
        return opened

    def _scrub_draft_text(self, raw_text: Any) -> str:
        if not isinstance(raw_text, str):
            raise Rejected("bili_draft_text_empty")
        cleaned = clean_text(raw_text)
        if not cleaned:
            raise Rejected("bili_draft_text_empty")
        if len(cleaned) > MAX_DRAFT_TEXT_CHARS:
            raise Rejected("bili_draft_text_too_long")
        if CREDENTIAL_RE.search(cleaned):
            raise Rejected("bili_draft_secret_blocked")
        secrets = self._all_secrets()
        try:
            scrubbed = safe_output(cleaned, secrets, limit=MAX_DRAFT_TEXT_CHARS)
        except Rejected:
            raise Rejected("bili_draft_secret_blocked") from None
        if not scrubbed or CREDENTIAL_RE.search(scrubbed):
            raise Rejected("bili_draft_secret_blocked")
        return scrubbed

    def _scrub_meta(self, raw: Any, *, limit: int) -> str:
        cleaned = clean_text(str(raw or ""))[:limit]
        if not cleaned:
            return ""
        if CREDENTIAL_RE.search(cleaned):
            return ""
        try:
            return safe_output(cleaned, self._all_secrets(), limit=limit)
        except Rejected:
            return ""

    async def _screen_draft_content(
        self,
        *,
        text: str,
        topic_hint: str,
        images: list[dict[str, Any]],
        budget_lane: str,
        work_id: str,
    ) -> None:
        ai = getattr(self.svc, "ai", None)
        if ai is None or not hasattr(ai, "screen"):
            return
        subject = "bili:dynamic_draft"
        payload: dict[str, Any] = {"bili_dynamic_draft_text": text}
        if topic_hint:
            payload["topic_hint"] = topic_hint

        model_images: list[ModelImage] = []
        for item in images:
            data_b64 = str(item.get("data_b64") or "")
            if not data_b64:
                continue
            raw_bytes = base64.b64decode(data_b64, validate=True)
            model_images.append(
                ModelImage(
                    data=data_b64,
                    mime_type="image/jpeg",
                    digest=hashlib.sha256(raw_bytes).hexdigest(),
                    resolution="low",
                )
            )

        with model_work("bili.draft_screen", work_id):
            if not model_images:
                await ai.screen(payload, subject, purpose="output", budget_lane=budget_lane)
                return
            # `ai.screen()` caps images at 2 per call; chunk 3-4 draft images safely.
            for idx in range(0, len(model_images), 2):
                chunk = [img.gate() for img in model_images[idx : idx + 2]]
                await ai.screen(
                    payload,
                    subject,
                    purpose="output",
                    budget_lane=budget_lane,
                    images=chunk,
                )

    def _day_start_ts(self, now: float) -> float:
        local = datetime.fromtimestamp(now, self.zone)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return start.timestamp()

    async def pending_count(self) -> int:
        await self.initialize()
        async with self.store.lock:
            row = await self.store.one(
                "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE status='pending_approval'"
            )
        return int(row[0]) if row is not None else 0

    async def count_created_today(
        self, *, source: str | None = None, exclude_sources: tuple[str, ...] = ()
    ) -> int:
        await self.initialize()
        start_ts = self._day_start_ts(self.clock())
        async with self.store.lock:
            if source is not None:
                row = await self.store.one(
                    "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE created_at>=? AND source=?",
                    (start_ts, source),
                )
            elif exclude_sources:
                slots = ",".join("?" for _ in exclude_sources)
                row = await self.store.one(
                    "SELECT COUNT(*) FROM bili_dynamic_drafts "
                    f"WHERE created_at>=? AND source NOT IN ({slots})",
                    (start_ts, *exclude_sources),
                )
            else:
                row = await self.store.one(
                    "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE created_at>=?",
                    (start_ts,),
                )
        return int(row[0]) if row is not None else 0

    async def list_drafts(self, *, status: str | None = None, limit: int = 50) -> dict[str, Any]:
        await self.initialize()
        if status is not None and status != "" and status not in VALID_DRAFT_STATUSES:
            raise Rejected("invalid_draft_status")
        bounded_limit = max(1, min(100, int(limit)))
        async with self.store.lock:
            pending_row = await self.store.one(
                "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE status='pending_approval'"
            )
            if status:
                rows = await self.store.all(
                    "SELECT * FROM bili_dynamic_drafts WHERE status=? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (status, bounded_limit),
                )
            else:
                rows = await self.store.all(
                    "SELECT * FROM bili_dynamic_drafts ORDER BY created_at DESC LIMIT ?",
                    (bounded_limit,),
                )
        items: list[dict[str, Any]] = []
        for row in rows:
            try:
                data = self._open_payload(str(row["id"]), row["payload"])
            except Exception:
                continue
            items.append(self._serialize_row(row, data))
        return {
            "items": items,
            "pending_count": int(pending_row[0]) if pending_row is not None else 0,
        }

    async def get_draft(self, draft_id: str) -> dict[str, Any]:
        await self.initialize()
        if not isinstance(draft_id, str) or not DRAFT_ID_RE.fullmatch(draft_id):
            raise Rejected("bili_draft_not_found")
        async with self.store.lock:
            row = await self.store.one(
                "SELECT * FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
        if row is None:
            raise Rejected("bili_draft_not_found")
        data = self._open_payload(draft_id, row["payload"])
        return self._serialize_row(row, data)

    async def get_image_bytes(self, draft_id: str, idx: int) -> tuple[bytes, str]:
        await self.initialize()
        if not isinstance(draft_id, str) or not DRAFT_ID_RE.fullmatch(draft_id):
            raise Rejected("bili_draft_not_found")
        if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < MAX_DRAFT_IMAGES):
            raise Rejected("bili_draft_image_not_found")
        async with self.store.lock:
            row = await self.store.one(
                "SELECT payload FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
        if row is None:
            raise Rejected("bili_draft_not_found")
        data = self._open_payload(draft_id, row["payload"])
        images = data.get("images")
        if not isinstance(images, list) or idx >= len(images):
            raise Rejected("bili_draft_image_not_found")
        entry = images[idx]
        if not isinstance(entry, dict) or not isinstance(entry.get("data_b64"), str):
            raise Rejected("bili_draft_image_not_found")
        try:
            raw = base64.b64decode(entry["data_b64"], validate=True)
        except (ValueError, binascii.Error):
            raise Rejected("bili_draft_image_not_found") from None
        return raw, "image/jpeg"

    async def create_draft(
        self,
        *,
        text: str,
        source: str = "admin",
        topic_hint: str = "",
        source_ref: str = "",
        images: list[Any] | None = None,
        budget_lane: str = "admin",
        daily_limit: int | None = None,
        daily_limit_source: str | None = None,
        daily_limit_exclude_sources: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        await self.initialize()
        clean_source = _sanitize_source(source)
        scrubbed_text = self._scrub_draft_text(text)
        clean_hint = self._scrub_meta(topic_hint, limit=MAX_TOPIC_HINT_CHARS)
        clean_ref = self._scrub_meta(source_ref, limit=MAX_SOURCE_REF_CHARS)

        raw_images = list(images or [])
        if len(raw_images) > MAX_DRAFT_IMAGES:
            raise Rejected("bili_draft_too_many_images")

        # Fast-fail queue/daily caps before spending image CPU or screening tokens.
        if await self.pending_count() >= MAX_PENDING_DRAFTS:
            raise Rejected("bili_draft_queue_full")
        if daily_limit is not None:
            used_today = await self.count_created_today(
                source=daily_limit_source,
                exclude_sources=daily_limit_exclude_sources,
            )
            if used_today >= int(daily_limit):
                raise Rejected("bili_draft_daily_limit")

        sanitized_images: list[dict[str, Any]] = []
        for item in raw_images:
            raw_bytes = _decode_b64_image_bytes(item)
            sanitized = await asyncio.to_thread(sanitize_draft_image, raw_bytes)
            sanitized_images.append(sanitized)

        draft_id = uuid.uuid4().hex[:16]
        await self._screen_draft_content(
            text=scrubbed_text,
            topic_hint=clean_hint,
            images=sanitized_images,
            budget_lane=budget_lane,
            work_id=draft_id,
        )

        payload_obj: dict[str, Any] = {
            "text": scrubbed_text,
            "topic_hint": clean_hint,
            "source_ref": clean_ref,
            "images": sanitized_images,
        }
        sealed = self.store.vault.seal(self._vault_context(draft_id), payload_obj)
        now = self.clock()
        start_ts = self._day_start_ts(now)
        async with self.store.transaction():
            cur_pending = await self.store.one(
                "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE status='pending_approval'"
            )
            if cur_pending is not None and int(cur_pending[0]) >= MAX_PENDING_DRAFTS:
                raise Rejected("bili_draft_queue_full")
            if daily_limit is not None:
                if daily_limit_source is not None:
                    cur_daily = await self.store.one(
                        "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE created_at>=? AND source=?",
                        (start_ts, daily_limit_source),
                    )
                elif daily_limit_exclude_sources:
                    slots = ",".join("?" for _ in daily_limit_exclude_sources)
                    cur_daily = await self.store.one(
                        "SELECT COUNT(*) FROM bili_dynamic_drafts "
                        f"WHERE created_at>=? AND source NOT IN ({slots})",
                        (start_ts, *daily_limit_exclude_sources),
                    )
                else:
                    cur_daily = await self.store.one(
                        "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE created_at>=?",
                        (start_ts,),
                    )
                if cur_daily is not None and int(cur_daily[0]) >= int(daily_limit):
                    raise Rejected("bili_draft_daily_limit")
            await self.store.db.execute(
                "INSERT INTO bili_dynamic_drafts "
                "(id, status, source, created_at, updated_at, published_at, dyn_id_str, "
                "error_code, payload) VALUES (?,?,?,?,?,NULL,NULL,NULL,?)",
                (draft_id, "pending_approval", clean_source, now, now, sealed),
            )
            row = await self.store.one(
                "SELECT * FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
        log.info(
            "event=bili_draft_created source=%s images=%d", clean_source, len(sanitized_images)
        )
        return self._serialize_row(row, payload_obj)

    async def update_draft(
        self,
        draft_id: str,
        *,
        text: str,
        budget_lane: str = "admin",
    ) -> dict[str, Any]:
        await self.initialize()
        if not isinstance(draft_id, str) or not DRAFT_ID_RE.fullmatch(draft_id):
            raise Rejected("bili_draft_not_found")
        scrubbed_text = self._scrub_draft_text(text)

        async with self.store.lock:
            row = await self.store.one(
                "SELECT * FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
        if row is None:
            raise Rejected("bili_draft_not_found")
        if row["status"] != "pending_approval":
            raise Rejected("bili_draft_not_pending")
        existing = self._open_payload(draft_id, row["payload"])
        images = existing.get("images") if isinstance(existing.get("images"), list) else []
        topic_hint = str(existing.get("topic_hint") or "")

        await self._screen_draft_content(
            text=scrubbed_text,
            topic_hint=topic_hint,
            images=images,
            budget_lane=budget_lane,
            work_id=draft_id,
        )

        updated_payload = {**existing, "text": scrubbed_text}
        sealed = self.store.vault.seal(self._vault_context(draft_id), updated_payload)
        now = self.clock()
        async with self.store.transaction():
            cur = await self.store.db.execute(
                "UPDATE bili_dynamic_drafts SET payload=?, updated_at=? "
                "WHERE id=? AND status='pending_approval'",
                (sealed, now, draft_id),
            )
            if cur.rowcount != 1:
                raise Rejected("bili_draft_not_pending")
            new_row = await self.store.one(
                "SELECT * FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
        return self._serialize_row(new_row, updated_payload)

    async def reject_draft(self, draft_id: str, reason: str = "") -> dict[str, Any]:
        await self.initialize()
        if not isinstance(draft_id, str) or not DRAFT_ID_RE.fullmatch(draft_id):
            raise Rejected("bili_draft_not_found")
        clean_reason = self._scrub_meta(reason, limit=MAX_REJECT_REASON_CHARS)
        now = self.clock()
        async with self.store.transaction():
            row = await self.store.one(
                "SELECT * FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
            if row is None:
                raise Rejected("bili_draft_not_found")
            if row["status"] != "pending_approval":
                raise Rejected("bili_draft_not_pending")
            existing = self._open_payload(draft_id, row["payload"])
            updated_payload = {**existing, "reject_reason": clean_reason}
            sealed = self.store.vault.seal(self._vault_context(draft_id), updated_payload)
            cur = await self.store.db.execute(
                "UPDATE bili_dynamic_drafts SET status='rejected', updated_at=?, payload=? "
                "WHERE id=? AND status='pending_approval'",
                (now, sealed, draft_id),
            )
            if cur.rowcount != 1:
                raise Rejected("bili_draft_not_pending")
            new_row = await self.store.one(
                "SELECT * FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
        log.info("event=bili_draft_rejected")
        return self._serialize_row(new_row, updated_payload)

    async def delete_draft(self, draft_id: str) -> bool:
        await self.initialize()
        if not isinstance(draft_id, str) or not DRAFT_ID_RE.fullmatch(draft_id):
            raise Rejected("bili_draft_not_found")
        async with self.store.transaction():
            row = await self.store.one(
                "SELECT status FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
            if row is None:
                raise Rejected("bili_draft_not_found")
            if row["status"] == "approved_publishing":
                raise Rejected("bili_draft_publishing")
            await self.store.db.execute(
                "DELETE FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
        return True

    async def _fetch_publish_credentials(self) -> dict[str, str]:
        watcher = getattr(self.svc, "bili_watcher", None)
        if watcher is None:
            raise Rejected("bili_credentials_missing")
        if hasattr(watcher, "publish_credentials"):
            creds = await watcher.publish_credentials()
        elif isinstance(getattr(watcher, "creds", None), dict):
            blocked_until = float(getattr(watcher, "blocked_until", 0.0) or 0.0)
            if blocked_until > self.clock():
                raise Rejected("bili_account_cooling_down")
            creds = dict(watcher.creds)
        elif hasattr(watcher, "download_credentials"):
            creds = await watcher.download_credentials()
        else:
            creds = {}
        cleaned = {
            str(k): str(v)
            for k, v in (creds or {}).items()
            if isinstance(k, str) and isinstance(v, str) and v
        }
        if not cleaned.get("sessdata") or not cleaned.get("bili_jct"):
            raise Rejected("bili_credentials_missing")
        return cleaned

    async def _finalize_publish_state(
        self,
        draft_id: str,
        *,
        status: str,
        dyn_id_str: str | None = None,
        published_at: float | None = None,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        now = self.clock()
        async with self.store.transaction():
            await self.store.db.execute(
                "UPDATE bili_dynamic_drafts "
                "SET status=?, updated_at=?, published_at=?, dyn_id_str=?, error_code=? "
                "WHERE id=?",
                (status, now, published_at, dyn_id_str, error_code, draft_id),
            )
            row = await self.store.one(
                "SELECT * FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
        data = self._open_payload(draft_id, row["payload"])
        return self._serialize_row(row, data)

    async def approve_and_publish(
        self,
        draft_id: str,
        *,
        approved_by: str,
    ) -> dict[str, Any]:
        """Atomically approve and publish one pending draft (kernel-only)."""
        await self.initialize()
        if approved_by not in VALID_APPROVERS:
            raise Rejected("bili_draft_approval_forbidden")
        if not isinstance(draft_id, str) or not DRAFT_ID_RE.fullmatch(draft_id):
            raise Rejected("bili_draft_not_found")

        # 1. Atomically transition pending_approval -> approved_publishing (no double-publish).
        now = self.clock()
        async with self.store.transaction():
            row = await self.store.one(
                "SELECT * FROM bili_dynamic_drafts WHERE id=?",
                (draft_id,),
            )
            if row is None:
                raise Rejected("bili_draft_not_found")
            if row["status"] != "pending_approval":
                raise Rejected("bili_draft_not_pending")
            cur = await self.store.db.execute(
                "UPDATE bili_dynamic_drafts "
                "SET status='approved_publishing', updated_at=?, error_code=NULL "
                "WHERE id=? AND status='pending_approval'",
                (now, draft_id),
            )
            if cur.rowcount != 1:
                raise Rejected("bili_draft_not_pending")
            payload = self._open_payload(draft_id, row["payload"])

        budget_lane = "admin" if approved_by == "admin" else "chat"
        dispatched_create = False
        async with self._publish_lock:
            try:
                # 2. Re-screen text + images outbound via gemini-decision-1 + safe_output.
                scrubbed_text = self._scrub_draft_text(payload.get("text", ""))
                topic_hint = str(payload.get("topic_hint") or "")
                images = payload.get("images")
                img_list = images if isinstance(images, list) else []
                if len(img_list) > MAX_DRAFT_IMAGES:
                    raise Rejected("bili_draft_too_many_images")
                await self._screen_draft_content(
                    text=scrubbed_text,
                    topic_hint=topic_hint,
                    images=img_list,
                    budget_lane=budget_lane,
                    work_id=draft_id,
                )

                # 3. Fetch Bilibili credentials from kernel store (never logged).
                cookies = await self._fetch_publish_credentials()

                # 4. Require connected domestic node_transport and upload images via BFS.
                nt = getattr(self.svc, "node_transport", None)
                if nt is None or not nt.connected():
                    raise Rejected("node_offline")

                uploaded_pics: list[dict[str, Any]] = []
                for img in img_list:
                    if not isinstance(img, dict) or not isinstance(img.get("data_b64"), str):
                        raise Rejected("bili_draft_image_invalid")
                    up_res = await nt.call(
                        "bili.upload_bfs",
                        {
                            "image_b64": img["data_b64"],
                            "mime_type": "image/jpeg",
                            "cookies": cookies,
                        },
                        timeout=30.0,
                    )
                    if not isinstance(up_res, dict):
                        raise Rejected("bili_upload_bfs_failed")
                    img_url = str(up_res.get("image_url") or "")
                    img_w = up_res.get("image_width")
                    img_h = up_res.get("image_height")
                    if (
                        not _BFS_IMAGE_URL_RE.fullmatch(img_url)
                        or isinstance(img_w, bool)
                        or isinstance(img_h, bool)
                        or not isinstance(img_w, int)
                        or not isinstance(img_h, int)
                        or img_w <= 0
                        or img_h <= 0
                    ):
                        raise Rejected("bili_upload_bfs_invalid")
                    uploaded_pics.append(
                        {
                            "img_src": img_url,
                            "img_width": img_w,
                            "img_height": img_h,
                        }
                    )

                # 5. Dispatch bili.dynamic_create — after dispatch, timeouts are publish_uncertain.
                if not nt.connected():
                    raise Rejected("node_offline")
                dispatched_create = True
                pub_res = await nt.call(
                    "bili.dynamic_create",
                    {
                        "text": scrubbed_text,
                        "pics": uploaded_pics,
                        "cookies": cookies,
                    },
                    timeout=30.0,
                )
                dyn_id_str = (
                    str(pub_res.get("dyn_id_str") or "").strip()
                    if isinstance(pub_res, dict)
                    else ""
                )
                if not dyn_id_str:
                    raise Rejected("node_invalid_response")
                published_at = self.clock()
                result = await self._finalize_publish_state(
                    draft_id,
                    status="published",
                    dyn_id_str=dyn_id_str,
                    published_at=published_at,
                    error_code=None,
                )
                log.info("event=bili_draft_published approved_by=%s", approved_by)
                return result
            except asyncio.CancelledError:
                if dispatched_create:
                    await asyncio.shield(
                        self._finalize_publish_state(
                            draft_id,
                            status="publish_uncertain",
                            error_code="cancelled_after_dispatch",
                        )
                    )
                else:
                    await asyncio.shield(
                        self._finalize_publish_state(
                            draft_id,
                            status="failed",
                            error_code="cancelled",
                        )
                    )
                raise
            except TimeoutError:
                target_status = "publish_uncertain" if dispatched_create else "failed"
                err = "node_rpc_timeout" if dispatched_create else "upload_timeout"
                log.warning("event=bili_draft_publish_%s code=%s", target_status, err)
                return await self._finalize_publish_state(
                    draft_id, status=target_status, error_code=err
                )
            except Rejected as exc:
                raw_code = str(exc)
                if raw_code in RISK_CODES:
                    watcher = getattr(self.svc, "bili_watcher", None)
                    if watcher is not None and hasattr(watcher, "_risk"):
                        try:
                            await watcher._risk(raw_code)
                        except Rejected:
                            pass
                if dispatched_create and raw_code in _UNCERTAIN_DISPATCH_ERRORS:
                    safe_err = _sanitize_error_code(raw_code, default="publish_uncertain")
                    log.warning("event=bili_draft_publish_uncertain code=%s", safe_err)
                    return await self._finalize_publish_state(
                        draft_id,
                        status="publish_uncertain",
                        error_code=safe_err,
                    )
                if (
                    raw_code in {"node_not_dispatched", "node_disconnected"}
                    and not dispatched_create
                ):
                    safe_err = "node_offline"
                elif raw_code == "node_not_dispatched":
                    safe_err = "node_offline"
                else:
                    safe_err = _sanitize_error_code(raw_code, default="publish_failed")
                log.warning("event=bili_draft_publish_failed code=%s", safe_err)
                return await self._finalize_publish_state(
                    draft_id,
                    status="failed",
                    error_code=safe_err,
                )
            except Exception:
                target_status = "publish_uncertain" if dispatched_create else "failed"
                safe_err = "publish_uncertain" if dispatched_create else "publish_failed"
                log.warning("event=bili_draft_publish_%s code=%s", target_status, safe_err)
                return await self._finalize_publish_state(
                    draft_id,
                    status=target_status,
                    error_code=safe_err,
                )
