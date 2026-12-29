"""Bounded public patrol handoff. Only the Bili plugin writes its live watched_index."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from hakimi_plugin_sdk.bili_common import BVID_RE
from hakimi_plugin_sdk.bili_http import build_watched_event_payload, public_patrol_candidate

from .bili_bridge_private_topics import _bili_on_world_event
from .plugin_bus.protocol import (
    _MAX_KV_KEYS_PER_PLUGIN,
    _VAULT_KV_PREFIX,
    ensure_plugin_kv_state_table,
)
from .roaming_logger import redact_public_summary
from .security import Rejected

log = logging.getLogger("hakimi")
PLUGIN = "bilibili_surf"
LIMIT = 8
SCHEMA = """
CREATE TABLE IF NOT EXISTS automation_bili_patrol (
  bvid TEXT PRIMARY KEY, day TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending','needs_native_video','done','skipped')),
  payload BLOB
);
"""


def enabled(bridge) -> bool:
    if not bridge.enabled or not getattr(bridge.s, "bili_patrol_delegate_to_automation", False):
        return False
    registry = getattr(bridge.svc, "modules", None)
    return registry is None or getattr(registry.get(PLUGIN), "enabled", True)


def completed(rows) -> dict[str, dict]:
    return {
        row["bvid"]: {
            "status": row["status"],
            "created": row["created"],
            "has_summary": row["status"] == "done",
            "actions": [],
        }
        for row in rows
        if row["status"] in {"done", "skipped"}
    }


async def _index_tx(bridge) -> dict:
    if not await bridge._table_exists("plugin_kv_state"):
        return {}
    row = await bridge.store.one(
        "SELECT payload FROM plugin_kv_state WHERE plugin_id=? AND state_key='watched_index'",
        (PLUGIN,),
    )
    if row is None:
        return {}
    try:
        index = bridge.store.vault.open(f"{_VAULT_KV_PREFIX}{PLUGIN}:watched_index", row[0])
        if isinstance(index["items"], dict) and all(
            isinstance(value, dict) for value in index["items"].values()
        ):
            return index["items"]
    except Exception:
        pass
    raise Rejected("bili_index_unavailable")


async def _blocked_tx(bridge, bvids) -> set[str]:
    """Never read the private topic, scope, credentials, or any old watch document."""
    if not bvids:
        return set()
    slots = ",".join("?" for _ in bvids)
    blocked = set()
    for table in ("bili_private_share_priority", "bili_watched_history"):
        if await bridge._table_exists(table):
            rows = await bridge.store.all(
                f"SELECT bvid FROM {table} WHERE bvid IN ({slots})", tuple(bvids)
            )
            blocked.update(row[0] for row in rows)
    if await bridge._table_exists("plugin_kv_state"):
        rows = await bridge.store.all(
            f"SELECT state_key FROM plugin_kv_state WHERE plugin_id=? AND state_key IN ({slots})",
            (PLUGIN, *(f"watched.{bv}" for bv in bvids)),
        )
        blocked.update(row[0].removeprefix("watched.") for row in rows)
    return blocked


def _open(bridge, row):
    try:
        data = bridge.store.vault.open(f"bili-patrol:{row['bvid']}:{row['day']}", row["payload"])
        if data["bvid"] == row["bvid"]:
            return public_patrol_candidate(data)
    except Exception:
        pass
    raise Rejected("bili_candidate_unavailable")


async def pending(bridge, now: float) -> list[dict]:
    if not enabled(bridge):
        return []
    async with bridge.store.lock:
        rows = await bridge.store.all(
            "SELECT * FROM automation_bili_patrol WHERE status='pending' AND expires>? "
            "ORDER BY created,bvid LIMIT ?",
            (now, LIMIT),
        )
        if not rows:
            return []
        blocked = await _blocked_tx(bridge, [r["bvid"] for r in rows])
        try:
            blocked.update(await _index_tx(bridge))
        except Rejected:
            return []
    result = []
    for row in rows:
        if row["bvid"] in blocked:
            continue
        try:
            data = _open(bridge, row)
        except Rejected:
            continue
        result.append({**data, "day": row["day"], "expires_at": row["expires"]})
    return result


async def queue_counts_tx(bridge, now: float) -> dict[str, int]:
    """Reflect completed native watches and private withdrawals before the next poll."""
    counts = {"bili_watch_result": 0, "needs_native_video": 0, "bili_expired": 0}
    rows = await bridge.store.all(
        "SELECT bvid,status,expires FROM automation_bili_patrol "
        "WHERE status IN ('pending','needs_native_video')"
    )
    blocked = await _blocked_tx(bridge, [r["bvid"] for r in rows])
    for row in rows:
        if row["bvid"] in blocked:
            continue
        if row["status"] == "needs_native_video":
            counts["needs_native_video"] += 1
        else:
            counts["bili_expired" if row["expires"] <= now else "bili_watch_result"] += 1
    return counts


async def exchange(bridge, candidates: list | None, now: float) -> dict[str, Any]:
    """Serialize deadline handback with inbox commits. Polling never renews the deadline."""
    store = bridge.store
    await bridge.initialize()
    async with store.transaction():
        active = enabled(bridge)
        rows = await store.all(
            "SELECT * FROM automation_bili_patrol "
            "ORDER BY status='needs_native_video' DESC,created,bvid"
        )
        if not active and not rows:
            return {"enabled": False}
        try:
            index = await _index_tx(bridge)
        except Rejected:
            # The plugin still has a live index and the previous patrol path.
            return {"enabled": False}
        offered = {}
        if active and candidates:
            for value in candidates[:LIMIT]:
                if not isinstance(value, dict) or any(
                    key in value
                    for key in ("private_scope", "owner_private", "private_first", "private_topic")
                ):
                    continue
                data = public_patrol_candidate(value)
                if not BVID_RE.fullmatch(data["bvid"]) or not data["title"]:
                    continue
                try:
                    bridge._check_item_secrets(data)
                except Rejected:
                    continue
                for key, field in data.items():
                    if isinstance(field, str) and key != "bvid":
                        data[key] = redact_public_summary(field)
                    elif isinstance(field, list):
                        data[key] = [redact_public_summary(line) for line in field]
                offered[data["bvid"]] = public_patrol_candidate(data)

        blocked = await _blocked_tx(bridge, set(offered).union(r["bvid"] for r in rows))
        finished = completed(rows)
        native, fallback, waiting = [], [], 0
        damaged = False
        for row in rows:
            bv = row["bvid"]
            if bv in finished:
                if index.get(bv, {}).get("status") != row["status"]:
                    continue
                del finished[bv]
            elif bv not in blocked:
                if row["status"] == "needs_native_video" and active:
                    state = index.get(bv, {})
                    if state.get("status") == "retryable" and state.get("retry_after", 0):
                        if state["retry_after"] <= now:
                            native.append(bv)
                        continue
                    if not state:
                        native.append(bv)
                        continue
                elif bv not in index:
                    if native:
                        # Finish the requested video first. Leave timed-out siblings for selection.
                        continue
                    try:
                        data = _open(bridge, row)
                        if active and now < row["expires"]:
                            waiting += 1
                            continue
                        fallback.append(
                            {
                                "bvid": bv,
                                "title": data["title"],
                                "up": data["author"],
                                "category": "",
                                "tags": data["tags"],
                            }
                        )
                    except Rejected:
                        damaged = True
            await store.db.execute("DELETE FROM automation_bili_patrol WHERE bvid=?", (bv,))

        if active and offered and not (native or fallback or waiting or finished or damaged):
            day = datetime.fromtimestamp(now, bridge.zone).date().isoformat()
            expires = now + bridge.s.bili_patrol_fallback_hours * 3600
            for bv, data in offered.items():
                if bv in blocked or bv in index:
                    continue
                blob = store.vault.seal(f"bili-patrol:{bv}:{day}", data)
                await store.db.execute(
                    "INSERT INTO automation_bili_patrol VALUES (?,?,?,?, 'pending', ?)",
                    (bv, day, now, expires, blob),
                )
                waiting += 1
        return {
            "enabled": active and not damaged,
            "completed": finished,
            "native": native[:2],
            "fallback": fallback,
            "waiting": waiting,
        }


async def handle_exchange(bus, session, frame) -> None:
    if session.plugin_id != PLUGIN or session.proxy is None:
        raise Rejected("plugin_scope_rejected")
    req_id, candidates = frame.get("id"), frame.get("candidates")
    if (
        not isinstance(req_id, str)
        or not req_id.strip()
        or len(req_id) > 128
        or (
            candidates is not None and (not isinstance(candidates, list) or len(candidates) > LIMIT)
        )
    ):
        raise Rejected("plugin_invalid_schema")
    if not session.proxy.enabled:
        raise Rejected("module_disabled")
    bridge = getattr(bus.service, "automation_bridge", None)
    result = await exchange(bridge, candidates, bus.clock()) if bridge else {"enabled": False}
    await bus.send_frame(
        session, {"type": "kernel.result", "id": req_id, "ok": True, "result": result}
    )


async def candidate_tx(bridge, item, now: float) -> dict:
    row = await bridge.store.one(
        "SELECT * FROM automation_bili_patrol WHERE bvid=? AND day=? AND status='pending' "
        "AND expires>? AND created<=?",
        (item.bvid, item.day, now, item.created + 300),
    )
    if (
        not enabled(bridge)
        or not row
        or item.bvid in await _index_tx(bridge)
        or (await _blocked_tx(bridge, [item.bvid]))
    ):
        raise Rejected("bili_candidate_unavailable")
    return _open(bridge, row)


async def apply(bridge, item, now: float) -> None:
    store, svc, bv = bridge.store, bridge.svc, item.bvid
    status = "done" if item.decision == "watched" else item.decision
    world = getattr(svc, "world_state", None)
    if status == "done" and not getattr(getattr(world, "experience", None), "ready", True):
        await world.initialize()
    async with store.transaction():
        data = await candidate_tx(bridge, item, now)
        if status == "done":
            await ensure_plugin_kv_state_table(store.db)
            count = await store.one(
                "SELECT COUNT(*) FROM plugin_kv_state WHERE plugin_id=?", (PLUGIN,)
            )
            if count[0] >= _MAX_KV_KEYS_PER_PLUGIN:
                raise Rejected("state_key_limit_exceeded")
            summary = redact_public_summary(item.summary)[:1200]
            highlights = [redact_public_summary(s)[:160] for s in item.highlights]
            text = f"公开文本批读 · {bv}\n{summary}"
            doc = {
                "bvid": bv,
                "created": now,
                "summary": text,
                "highlights": highlights,
                "actions": [],
            }
            key = f"watched.{bv}"
            await store.db.execute(
                "INSERT INTO plugin_kv_state(plugin_id,state_key,payload,updated) VALUES (?,?,?,?)",
                (PLUGIN, key, store.vault.seal(f"{_VAULT_KV_PREFIX}{PLUGIN}:{key}", doc), now),
            )
            payload = build_watched_event_payload(
                bvid=bv,
                learning_seconds=0,
                private_first=False,
                title=redact_public_summary(data["title"]),
                summary=summary,
            )
            payload["automation_bridge"] = True
            if world is not None:
                event = world.make_event(
                    PLUGIN, "bili_video_watched", payload, now=now, business_key=bv
                )
                event, created = await world.insert_event_tx(event)
        await store.db.execute(
            "UPDATE automation_bili_patrol SET status=?,created=?,"
            "payload=CASE WHEN ?='needs_native_video' THEN payload ELSE NULL END WHERE bvid=?",
            (status, now, status, bv),
        )
        await bridge._write_receipt(item.id, status="applied", detail=item.decision, now=now)
    if status != "done":
        return
    # The event and receipt are durable. Do not retry billing if a subscriber is offline.
    if world is not None and created:
        try:
            await world.notify_event(event)
        except Exception:
            log.info("event=automation_bili_notify_failed")
    diary = bridge._diary()
    if diary is not None:
        try:
            # Same receipt key used later by PatrolDiary.record_milestone.
            await diary.patrol("bili-account:" + bv, text, now=now)
        except Exception:
            log.info("event=automation_bili_diary_deferred")
    bus = getattr(svc, "plugin_bus", None)
    if bus is not None:
        try:
            await _bili_on_world_event(
                bus,
                None,
                "bili_video_watched",
                payload,
                {
                    "report_text": text,
                    "mood_longnick": item.mood_longnick,
                },
            )
        except Exception:
            log.info("event=automation_bili_report_failed")
