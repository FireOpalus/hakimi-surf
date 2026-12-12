"""PluginBus world/session hooks and private-topic handlers for `bilibili_surf`."""

from __future__ import annotations

import importlib
import math
import re
import uuid
from typing import Any

from hakimi_plugin_sdk.bili_common import BVID_RE

from .bili_bridge_common import (
    _BILI_PRIVATE_HANDLE_MAX_COMMITS,
    _BILI_PRIVATE_HANDLE_TTL_SECONDS,
    _BILI_PRIVATE_SHARE_PRIORITY_SECONDS,
    _MAX_BILI_PRIVATE_HANDLES,
    _facade_attr,
)
from .bot_server import is_persona_owner
from .models import Message
from .plugin_bus import _sanitize_payload, _scrub_json_secrets
from .roaming_logger import redact_public_summary
from .security import Rejected, safe_output
from .social import owner_target, permits_chat_export
from .world_state import private_event_audience


async def _ensure_private_tables(db: Any) -> None:
    fn = _facade_attr("ensure_bili_private_tables", None)
    if fn is None:
        fn = importlib.import_module("hakimi.bili_bridge").ensure_bili_private_tables
    await fn(db)


def _bili_private_handles(session: Any) -> dict[str, dict[str, Any]]:
    return session.domain_state.setdefault("bili_private_handles", {})


def _bili_on_session_close(_bus: Any, session: Any) -> None:
    handles = session.domain_state.pop("bili_private_handles", None)
    if isinstance(handles, dict):
        handles.clear()


async def _bili_on_world_event(
    bus: Any,
    _session: Any,
    event_type: str,
    raw_payload: dict[str, Any],
    frame: dict[str, Any],
) -> None:
    if event_type != "bili_video_watched":
        return
    owner_target_fn = _facade_attr("owner_target", owner_target)
    redact_fn = _facade_attr("redact_public_summary", redact_public_summary)
    safe_out_fn = _facade_attr("safe_output", safe_output)
    raw_report = frame.get("report_text")
    raw_longnick = frame.get("mood_longnick")
    if isinstance(raw_report, str) and raw_report.strip():
        if not raw_payload.get("private_first") or raw_payload.get("owner_private"):
            report_target = owner_target_fn(
                bus.s,
                getattr(bus.s, "owner_delivery_platform", "onebot"),
                bus.clock(),
                "patrol-report",
            )
            if report_target is not None and hasattr(bus.store, "save_report"):
                try:
                    redacted_report = redact_fn(
                        safe_out_fn(raw_report, bus.all_secrets(), limit=1100)
                    )
                except Rejected:
                    redacted_report = ""
                if redacted_report:
                    await bus.store.save_report(
                        bus.store.subject(report_target),
                        redacted_report,
                        public=not bool(raw_payload.get("private_first")),
                    )
    if (
        isinstance(raw_longnick, str)
        and raw_longnick.strip()
        and not raw_payload.get("private_first")
        and (registry := getattr(bus.service, "modules", None)) is not None
        and hasattr(registry, "apply_presence")
    ):
        await registry.apply_presence(raw_longnick[:80], kind="patrol")


async def _bili_on_world_activity(
    bus: Any,
    session: Any,
    frame: dict[str, Any],
    updated_at: float,
) -> None:
    if session.plugin_id != "bilibili_surf":
        raise Rejected("plugin_scope_rejected")
    active = frame.get("active")
    if not isinstance(active, bool):
        raise Rejected("plugin_invalid_schema")
    ws = getattr(bus.service, "world_state", None)
    if ws is not None and hasattr(ws, "experience"):
        exp = ws.experience
        if not getattr(exp, "ready", True) and hasattr(ws, "initialize"):
            await ws.initialize()
        await exp.bili_reading(active, updated_at)


def _bili_sanitize_node_response(
    bus: Any,
    _session: Any,
    action: str,
    raw_obj: dict[str, Any],
) -> Any:
    if action.startswith("bili."):
        scrub_fn = _facade_attr("_scrub_json_secrets", _scrub_json_secrets)
        return scrub_fn(raw_obj, bus.all_secrets())
    sanitize_fn = _facade_attr("_sanitize_payload", _sanitize_payload)
    return sanitize_fn(raw_obj, bus.s)


async def _next_bili_private_topic(
    bus: Any,
    sessions: Any,
    session_list: list[tuple[str, Message]],
    secrets_list: list[str],
) -> dict[str, Any] | None:
    permits_fn = _facade_attr("permits_chat_export", permits_chat_export)
    redact_fn = _facade_attr("redact_public_summary", redact_public_summary)
    safe_out_fn = _facade_attr("safe_output", safe_output)
    best: dict[str, Any] | None = None
    for _, msg in session_list:
        if msg.kind != "private" or not permits_fn(msg, bus.s, "bilibili_surf"):
            continue
        try:
            epoch, turns = await sessions.private_request_window(msg)
        except Exception:
            continue
        candidates: list[dict[str, Any]] = []
        scope = bus.store.session_scope(msg)
        for item in turns:
            raw = str(item.get("text", ""))
            if item.get("role") != "user":
                continue
            video = re.search(r"视频|[Bb]站|哔哩哔哩|bilibili", raw, re.I)
            interest = re.search(r"想了解|感兴趣", raw)
            if not video and not interest:
                continue
            requested = video and re.search(r"找|想看|推荐|帮我|给我|有没有|求", raw)
            specificity = 2 if requested else int(bool(interest))
            try:
                text = redact_fn(safe_out_fn(raw, secrets_list, limit=80))
            except Rejected:
                continue
            if not text:
                continue
            seq = item["seq"]
            event = item.get("event_id")
            receipt = bus.store.vault.digest(
                "bili-private-request-v1",
                scope,
                epoch,
                ("event", event) if event else ("seq", seq),
            )
            stamp = item.get("created_at")
            if (
                isinstance(stamp, bool)
                or not isinstance(stamp, int | float)
                or not math.isfinite(stamp)
            ):
                stamp = 0
            rank = (specificity, stamp, seq)
            candidates.append(
                {
                    "source": msg,
                    "epoch": epoch,
                    "receipt": receipt,
                    "text": text,
                    "priority": rank,
                    "scope": scope,
                }
            )
        if not candidates:
            continue
        keys = tuple(c["receipt"] for c in candidates)
        async with bus.store.lock:
            if await bus.table_exists("bili_served_private_topics"):
                rows = await bus.store.all(
                    "SELECT receipt FROM bili_served_private_topics WHERE receipt IN ("
                    + ",".join("?" for _ in keys)
                    + ")",
                    keys,
                )
                served = {r[0] for r in rows}
            else:
                served = set()
        for topic in candidates:
            if topic["receipt"] not in served and (
                best is None or topic["priority"] > best["priority"]
            ):
                best = topic
    return best


async def _handle_bili_memory_preferences(bus: Any, session: Any, frame: dict[str, Any]) -> None:
    if session.plugin_id != "bilibili_surf" or session.proxy is None:
        raise Rejected("plugin_scope_rejected")
    req_id = frame.get("id")
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
        raise Rejected("plugin_invalid_schema")
    if not session.proxy.enabled:
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": "module_disabled"},
        )
        return

    async with bus.store.transaction():
        await _ensure_private_tables(bus.store.db)
    sessions = getattr(bus.service, "sessions", None)
    runtime = getattr(bus.store, "runtime", None)
    if sessions is None or runtime is None or not hasattr(runtime, "sessions"):
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {"preferences": {}, "private_topic": None},
            },
        )
        return

    secrets_list = bus.all_secrets()
    try:
        session_list = await runtime.sessions()
    except Exception:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {"preferences": {}, "private_topic": None},
            },
        )
        return

    next_topic_fn = _facade_attr("_next_bili_private_topic", _next_bili_private_topic)
    private = await next_topic_fn(bus, sessions, session_list, secrets_list)
    if private is not None:
        is_owner_fn = _facade_attr("is_persona_owner", is_persona_owner)
        audience_fn = _facade_attr("private_event_audience", private_event_audience)
        handles_fn = _facade_attr("_bili_private_handles", _bili_private_handles)
        max_commits = _facade_attr(
            "_BILI_PRIVATE_HANDLE_MAX_COMMITS", _BILI_PRIVATE_HANDLE_MAX_COMMITS
        )
        max_handles = _facade_attr("_MAX_BILI_PRIVATE_HANDLES", _MAX_BILI_PRIVATE_HANDLES)
        handle_ttl = _facade_attr(
            "_BILI_PRIVATE_HANDLE_TTL_SECONDS", _BILI_PRIVATE_HANDLE_TTL_SECONDS
        )
        preferred: Message = private["source"]
        owner_private = bool(is_owner_fn(preferred, bus.s))
        audience = audience_fn(
            bus.s,
            preferred.user_id,
            platform=preferred.platform,
            bot_id=preferred.bot_id,
        )
        handle_id = uuid.uuid4().hex
        issued_at = bus.clock()
        handles = handles_fn(session)
        stale_handles = [
            key
            for key, item in handles.items()
            if issued_at >= float(item.get("expires_at", 0.0))
            or int(item.get("commits", 0)) >= max_commits
        ]
        for key in stale_handles:
            handles.pop(key, None)
        if len(handles) >= max_handles:
            oldest_key = next(iter(handles))
            handles.pop(oldest_key, None)
        handles[handle_id] = {
            "source": preferred,
            "epoch": private["epoch"],
            "receipt": private["receipt"],
            "scope": private["scope"],
            "audience": audience,
            "owner_private": owner_private,
            "issued_at": issued_at,
            "expires_at": issued_at + handle_ttl,
            "commits": 0,
        }
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": True,
                "result": {
                    "preferences": {
                        "recent_chat_topics": [private["text"]],
                        "private_topic_refs": ["recent_chat_topics:0"],
                    },
                    "private_topic": {
                        "handle": handle_id,
                        "owner_private": owner_private,
                        "audience": audience,
                        "session_scope": private["scope"],
                    },
                },
            },
        )
        return

    permits_fn = _facade_attr("permits_chat_export", permits_chat_export)
    redact_fn = _facade_attr("redact_public_summary", redact_public_summary)
    safe_out_fn = _facade_attr("safe_output", safe_output)
    topics: dict[str, list[str]] = {}
    now = bus.clock()

    def add_topic(field_name: str, raw_val: str, *, count: int, length: int) -> None:
        values = topics.get(field_name, [])
        if len(values) >= count:
            return
        try:
            text = redact_fn(safe_out_fn(raw_val, secrets_list, limit=length))
        except Rejected:
            return
        if text and text not in values:
            topics.setdefault(field_name, []).append(text)

    for _, msg in session_list[:20]:
        if msg.kind != "group" or not permits_fn(msg, bus.s, "bilibili_surf"):
            continue
        try:
            view = await sessions.dual.view(msg)
            snap = await sessions.snapshot(msg)
        except Exception:
            continue
        for entry in view.get("entries", []):
            if (
                not entry.get("deleted")
                and (not entry.get("expires") or entry["expires"] > now)
                and (entry.get("slot") == "preferences" or entry.get("kind") == "chronicle")
            ):
                add_topic("community_topics", str(entry.get("text", "")), count=10, length=120)
        for item in reversed(snap.get("recent_messages", [])[-6:]):
            if item.get("role") == "user":
                add_topic("recent_chat_topics", str(item.get("text", "")), count=5, length=80)

    await bus.send_frame(
        session,
        {
            "type": "kernel.result",
            "id": req_id,
            "ok": True,
            "result": {"preferences": topics, "private_topic": None},
        },
    )


async def _handle_bili_private_topic_commit(bus: Any, session: Any, frame: dict[str, Any]) -> None:
    if session.plugin_id != "bilibili_surf" or session.proxy is None:
        raise Rejected("plugin_scope_rejected")
    req_id = frame.get("id")
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
        raise Rejected("plugin_invalid_schema")
    if not session.proxy.enabled:
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": "module_disabled"},
        )
        return

    handle = frame.get("handle")
    bvid = frame.get("bvid")
    if not isinstance(handle, str) or not handle.strip() or len(handle) > 128:
        raise Rejected("plugin_invalid_schema")
    if not isinstance(bvid, str) or not BVID_RE.fullmatch(bvid):
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": "invalid_bvid"},
        )
        return

    handles_fn = _facade_attr("_bili_private_handles", _bili_private_handles)
    max_commits = _facade_attr("_BILI_PRIVATE_HANDLE_MAX_COMMITS", _BILI_PRIVATE_HANDLE_MAX_COMMITS)
    priority_seconds = _facade_attr(
        "_BILI_PRIVATE_SHARE_PRIORITY_SECONDS", _BILI_PRIVATE_SHARE_PRIORITY_SECONDS
    )
    permits_fn = _facade_attr("permits_chat_export", permits_chat_export)

    now = bus.clock()
    handles = handles_fn(session)
    entry = handles.get(handle)
    if entry is None:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_request_revoked",
            },
        )
        return
    if now >= float(entry.get("expires_at", 0.0)) or int(entry.get("commits", 0)) >= max_commits:
        handles.pop(handle, None)
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_request_revoked",
            },
        )
        return

    sessions = getattr(bus.service, "sessions", None)
    preferred: Message = entry["source"]
    try:
        current_epoch = (
            await sessions.current_epoch(preferred)
            if sessions is not None and hasattr(sessions, "current_epoch")
            else None
        )
    except Exception:
        current_epoch = None
    if not permits_fn(preferred, bus.s, "bilibili_surf") or current_epoch != entry["epoch"]:
        handles.pop(handle, None)
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_request_revoked",
            },
        )
        return

    now = bus.clock()
    if now >= float(entry.get("expires_at", 0.0)):
        handles.pop(handle, None)
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_request_revoked",
            },
        )
        return
    expires_at = now + priority_seconds
    try:
        async with bus.store.transaction():
            await _ensure_private_tables(bus.store.db)
            await bus.store.db.execute(
                "INSERT OR IGNORE INTO bili_served_private_topics(receipt) VALUES (?)",
                (entry["receipt"],),
            )
            await bus.store.db.execute(
                "DELETE FROM bili_private_share_priority WHERE expires_at<=?",
                (now,),
            )
            await bus.store.db.execute(
                "INSERT OR REPLACE INTO bili_private_share_priority "
                "(bvid, session_scope, expires_at) VALUES (?,?,?)",
                (bvid, entry["scope"], expires_at),
            )
    except Exception:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_private_commit_failed",
            },
        )
        return

    commits = int(entry.get("commits", 0)) + 1
    entry["commits"] = commits
    if commits >= max_commits:
        handles.pop(handle, None)

    await bus.send_frame(
        session,
        {
            "type": "kernel.result",
            "id": req_id,
            "ok": True,
            "result": {
                "committed": True,
                "owner_private": bool(entry["owner_private"]),
                "audience": str(entry["audience"]),
                "session_scope": str(entry["scope"]),
            },
        },
    )
