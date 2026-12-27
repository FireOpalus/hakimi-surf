"""Kernel bridge for 「小猫随手涂鸦板」 via remote `doc_render.render_doodle` RPC.

Mirrors ``src/hakimi/text_card.py``:
- Scrubs and strictly validates every ``DoodleSpec`` in-kernel BEFORE crossing the
  plugin bus (secret protection + payload/pixel/vertex/text bounds).
- Routes rendering to the isolated ``doc_render`` remote plugin container via
  ``PluginBus.invoke_tool``, with bounded magic-byte validation on returned blobs.
- Honors ``DOC_RENDER_REMOTE_ONLY`` and provides optional local fallback when available.
- Tracks per-user daily doodle quotas in SQLite using hashed opaque subjects.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from typing import Any

from hakimi_plugin_sdk.doodle_schema import (
    DOODLE_MAX_OUTPUT_BYTES,
    DoodleSpec,
    build_diary_mood_doodle_spec,
    build_preset_doodle_spec,
    resolve_doodle_mood,
    sanitize_doodle_spec_json,
)

from . import text_card
from .models import Message
from .security import Rejected, configured_secrets, safe_output
from .sqlite_ddl import exec_ddl_statements

log = logging.getLogger("hakimi")

DOC_RENDER_PLUGIN_ID = "doc_render"
DOC_RENDER_DOODLE_ACTION = "doc_render.render_doodle"
MAX_REMOTE_DOODLE_BYTES = DOODLE_MAX_OUTPUT_BYTES

_DOC_RENDER_FALLBACK_ERRORS = frozenset(
    {
        "plugin_offline",
        "plugin_disabled",
        "plugin_disconnected",
        "plugin_not_dispatched",
        "plugin_rpc_timeout",
        "action_not_found",
        "plugin_internal_error",
        "plugin_blob_backpressure",
        "plugin_blob_corrupt",
        "plugin_blob_invalid",
        "render_failed",
    }
)

_DOODLE_ATTEMPTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS doodle_attempts (
    day TEXT NOT NULL,
    subject TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS doodle_attempts_day_subj ON doodle_attempts(day, subject);
"""

_BRIDGE_LOCK = threading.Lock()
_REMOTE_PLUGIN_BUS: Any = None
_REMOTE_ONLY: bool | None = None
_INITIALIZED_STORE_IDS: set[int] = set()


def configure_remote_bridge(plugin_bus: Any, *, remote_only: bool | None = None) -> None:
    """Bind or clear the process-wide PluginBus handle for doodle rendering."""
    global _REMOTE_PLUGIN_BUS, _REMOTE_ONLY
    with _BRIDGE_LOCK:
        _REMOTE_PLUGIN_BUS = plugin_bus
        _REMOTE_ONLY = remote_only


def _get_bridge_state() -> tuple[Any, bool | None]:
    with _BRIDGE_LOCK:
        bus, remote_only = _REMOTE_PLUGIN_BUS, _REMOTE_ONLY
    if bus is None and remote_only is None:
        return text_card._get_bridge_state()
    if bus is None:
        fallback_bus, _ = text_card._get_bridge_state()
        return fallback_bus, remote_only
    return bus, remote_only


def _resolve_remote_only(explicit: bool | None, configured: bool | None) -> bool:
    if explicit is not None:
        return bool(explicit)
    if configured is not None:
        return bool(configured)
    return os.getenv("DOC_RENDER_REMOTE_ONLY", "").strip().lower() in {"1", "true", "yes", "on"}


def doc_render_doodle_online(bus: Any = None) -> bool:
    """Return True when the remote `doc_render` plugin advertises `doc_render.render_doodle`."""
    resolved = bus
    if resolved is None:
        resolved, _ = _get_bridge_state()
    if resolved is None:
        return False
    has_tool = getattr(resolved, "has_tool", None)
    if callable(has_tool):
        return bool(has_tool(DOC_RENDER_PLUGIN_ID, DOC_RENDER_DOODLE_ACTION))
    is_online = getattr(resolved, "is_plugin_online", None)
    if callable(is_online):
        return bool(is_online(DOC_RENDER_PLUGIN_ID))
    return False


def _local_renderer_available() -> bool:
    try:
        import PIL  # noqa: F401

        from plugins.doc_render import doodle as _local_doodle  # noqa: F401
    except ImportError:
        return False
    return True


def can_render_doodle(bus: Any = None, *, remote_only: bool | None = None) -> bool:
    """Return True if doodle rendering is possible (remote online, or local fallback permitted)."""
    configured_bus, configured_remote_only = _get_bridge_state()
    active_bus = bus if bus is not None else configured_bus
    if doc_render_doodle_online(active_bus):
        return True
    if _resolve_remote_only(remote_only, configured_remote_only):
        return False
    return _local_renderer_available()


def scrub_and_validate_doodle_spec(
    raw_spec: str | dict[str, Any] | DoodleSpec,
    *,
    settings: Any = None,
) -> tuple[str, DoodleSpec]:
    """Validate bounds and scrub configured secrets from a doodle specification.

    Returns ``(canonical_json, validated_spec)`` or raises ``Rejected("doodle_spec_invalid")``.
    """
    if isinstance(raw_spec, DoodleSpec):
        raw_json = raw_spec.model_dump_json(exclude_none=True)
    elif isinstance(raw_spec, dict):
        try:
            raw_json = json.dumps(
                raw_spec, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            )
        except (ValueError, TypeError):
            raise Rejected("doodle_spec_invalid") from None
    elif isinstance(raw_spec, str):
        raw_json = raw_spec
    else:
        raise Rejected("doodle_spec_invalid")

    secrets = configured_secrets(settings) if settings is not None else ()

    def _scrub(text: str, limit: int) -> str:
        return safe_output(text, secrets, limit=limit)

    canonical = sanitize_doodle_spec_json(raw_json, secrets=secrets, scrub_fn=_scrub)
    if canonical is None:
        raise Rejected("doodle_spec_invalid")
    spec = DoodleSpec.model_validate_json(canonical)
    return canonical, spec


def _validate_doodle_blob(raw: Any, *, expected_fmt: str) -> tuple[bytes, str, str]:
    if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > DOODLE_MAX_OUTPUT_BYTES:
        raise Rejected("render_failed")
    data = bytes(raw)
    is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
    is_jpeg = data.startswith(b"\xff\xd8\xff")
    if expected_fmt == "png":
        if not is_png:
            raise Rejected("render_failed")
        return data, "image/png", "doodle.png"
    if expected_fmt == "jpeg":
        if not is_jpeg:
            raise Rejected("render_failed")
        return data, "image/jpeg", "doodle.jpg"
    raise Rejected("render_failed")


async def _invoke_remote_render_doodle(
    bus: Any,
    canonical_json: str,
    *,
    expected_fmt: str,
    timeout: float = 20.0,  # noqa: ASYNC109
) -> tuple[bytes, str, str]:
    res = await bus.invoke_tool(
        DOC_RENDER_PLUGIN_ID,
        DOC_RENDER_DOODLE_ACTION,
        {"spec_json": canonical_json},
        max_request_blob_bytes=0,
        max_response_blob_bytes=MAX_REMOTE_DOODLE_BYTES,
        timeout=timeout,
    )
    return _validate_doodle_blob(getattr(res, "blob", None), expected_fmt=expected_fmt)


def _render_doodle_local(canonical_json: str) -> tuple[bytes, str, str]:
    try:
        from plugins.doc_render.doodle import DoodleRenderError, render_doodle_bytes
    except ImportError:
        raise Rejected("doc_render_remote_unavailable") from None
    try:
        rendered = render_doodle_bytes(canonical_json, max_bytes=DOODLE_MAX_OUTPUT_BYTES)
    except DoodleRenderError as exc:
        raise Rejected(exc.code) from None
    except TimeoutError:
        raise Rejected("render_failed") from None
    return _validate_doodle_blob(rendered.image_bytes, expected_fmt=rendered.format)


async def render_doodle_async(
    spec: str | dict[str, Any] | DoodleSpec,
    *,
    plugin_bus: Any = None,
    settings: Any = None,
    remote_only: bool | None = None,
    timeout: float = 20.0,  # noqa: ASYNC109
) -> tuple[bytes, str, str]:
    """Scrub, validate, and render a doodle via remote `doc_render` (or local fallback)."""
    canonical_json, parsed_spec = scrub_and_validate_doodle_spec(spec, settings=settings)
    configured_bus, configured_remote_only = _get_bridge_state()
    bus = plugin_bus if plugin_bus is not None else configured_bus
    strict = _resolve_remote_only(remote_only, configured_remote_only)

    if doc_render_doodle_online(bus):
        try:
            return await _invoke_remote_render_doodle(
                bus,
                canonical_json,
                expected_fmt=parsed_spec.format,
                timeout=timeout,
            )
        except Rejected as exc:
            if str(exc) in _DOC_RENDER_FALLBACK_ERRORS:
                if strict:
                    raise Rejected("doc_render_remote_unavailable") from None
                log.warning("event=doc_render_doodle_fallback reason=%s", str(exc))
            else:
                raise
    elif strict:
        raise Rejected("doc_render_remote_unavailable")

    return await asyncio.to_thread(_render_doodle_local, canonical_json)


# ---------------------------------------------------------------------------
# Per-user daily doodle quota in SQLite (opaque hashed subject)
# ---------------------------------------------------------------------------


async def _ensure_doodle_table(store: Any) -> bool:
    if store is None or getattr(store, "db", None) is None or not hasattr(store, "transaction"):
        return False
    db_id = id(store.db)
    if db_id in _INITIALIZED_STORE_IDS:
        return True
    async with store.transaction():
        await exec_ddl_statements(store.db, _DOODLE_ATTEMPTS_SCHEMA)
    if len(_INITIALIZED_STORE_IDS) > 128:
        _INITIALIZED_STORE_IDS.clear()
    _INITIALIZED_STORE_IDS.add(db_id)
    return True


async def doodle_quota_remaining(
    store: Any,
    message: Message,
    settings: Any,
    *,
    is_owner_private: bool = False,
) -> tuple[bool, int, int]:
    """Return ``(allowed, used_today, daily_limit)`` for ``message``'s sender."""
    if not bool(getattr(settings, "doodle_enabled", True)):
        return False, 0, 0
    limit = max(0, int(getattr(settings, "doodle_daily_limit_per_user", 10)))
    if not await _ensure_doodle_table(store):
        return (True if is_owner_private else limit > 0), 0, limit
    day = store.local_now().date().isoformat()
    subject = store.subject(message)
    async with store.lock:
        row = await store.one(
            "SELECT COUNT(*) FROM doodle_attempts WHERE day=? AND subject=?",
            (day, subject),
        )
    used = int(row[0]) if row else 0
    if is_owner_private:
        return True, used, limit
    return (limit > 0 and used < limit), used, limit


async def record_doodle_attempt(store: Any, message: Message) -> None:
    """Persist one delivered doodle attempt for daily quota enforcement (prunes >7d rows)."""
    if not await _ensure_doodle_table(store):
        return
    day = store.local_now().date().isoformat()
    subject = store.subject(message)
    now = time.time()
    async with store.transaction():
        await store.db.execute(
            "INSERT INTO doodle_attempts(day, subject, created) VALUES (?,?,?)",
            (day, subject, now),
        )
        await store.db.execute(
            "DELETE FROM doodle_attempts WHERE created<?",
            (now - 7 * 86400,),
        )


# ---------------------------------------------------------------------------
# Read-only patrol diary mood reader (ZERO Drive / SQLite writes)
# ---------------------------------------------------------------------------


async def read_today_diary_mood_text(
    service: Any,
    *,
    allow_private_summary: bool = False,
) -> tuple[str, str]:
    """Read today's patrol diary summary strictly read-only without mutating Drive or SQLite.

    Returns ``(day_iso, summary_text)``. When ``allow_private_summary`` is False (all
    public groups and non-owner DMs), only public patrol summaries/digests are inspected.
    """
    diary = getattr(service, "diary", None)
    store = getattr(service, "store", None)
    if diary is not None and hasattr(diary, "local"):
        day = diary.local().date().isoformat()
    elif store is not None and hasattr(store, "local_now"):
        day = store.local_now().date().isoformat()
    else:
        day = time.strftime("%Y-%m-%d")

    if diary is None or store is None or getattr(store, "db", None) is None:
        return day, ""

    try:
        async with store.lock:
            table_exists = await store.one(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='roaming_summaries'"
            )
            row = None
            if table_exists:
                if allow_private_summary:
                    row = await store.one(
                        "SELECT status, payload FROM roaming_summaries WHERE day=?",
                        (day,),
                    )
                else:
                    pub_table = await store.one(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='roaming_public_summaries'"
                    )
                    if pub_table:
                        row = await store.one(
                            "SELECT status, payload, source_digest FROM roaming_summaries "
                            "WHERE day=? AND day IN (SELECT day FROM roaming_public_summaries)",
                            (day,),
                        )
                        # A legacy public summary may include a now-withheld event.
                        # Preserve clean summaries generated from filtered inputs.
                        if row and not await diary.summary_is_clean_tx(day, row):
                            row = None
        if row and row["status"] == "done" and row["payload"]:
            key = store.vault.digest("daily-summary", service.s.namespace, day)
            opened = store.vault.open(key, row["payload"])
            if isinstance(opened, str) and opened.strip():
                return day, opened.strip()
    except Exception:
        pass

    # Fallback: read-only public digest (never includes private_chat).
    if hasattr(diary, "public_digest"):
        try:
            digest = await diary.public_digest(day)
            if isinstance(digest, dict):
                summaries = digest.get("public_summaries") or []
                world_events = digest.get("world_events") or []
                snippets = [
                    str(item).strip()
                    for item in (*summaries[-2:], *world_events[-2:])
                    if isinstance(item, str) and item.strip()
                ]
                if snippets:
                    return day, "；".join(snippets)[:320]
        except Exception:
            pass
    return day, ""


_NATURAL_DOODLE_CUE_RE = re.compile(
    r"(?:涂鸦|小画板|画板|简笔画|火柴人|四格(?:漫画|涂鸦)?|"
    r"画(?:一?[张幅个只部篇组份]|出来|下来|一下|一画|画|图|小漫画|漫画|表情|自己|猫)|"
    r"\bdoodle\b|\bdraw\s+(?:a|an|me|us|this|that|something|cat|comic|doodle|picture)\b)",
    re.IGNORECASE,
)


def natural_doodle_cue(*texts: str) -> bool:
    """Return True when user text naturally asks for a doodle, sketch, or comic."""
    return any(
        isinstance(item, str) and item and _NATURAL_DOODLE_CUE_RE.search(item) for item in texts
    )


__all__ = [
    "DOC_RENDER_DOODLE_ACTION",
    "DOC_RENDER_PLUGIN_ID",
    "MAX_REMOTE_DOODLE_BYTES",
    "build_diary_mood_doodle_spec",
    "build_preset_doodle_spec",
    "can_render_doodle",
    "configure_remote_bridge",
    "doc_render_doodle_online",
    "doodle_quota_remaining",
    "natural_doodle_cue",
    "read_today_diary_mood_text",
    "record_doodle_attempt",
    "render_doodle_async",
    "resolve_doodle_mood",
    "scrub_and_validate_doodle_spec",
]
