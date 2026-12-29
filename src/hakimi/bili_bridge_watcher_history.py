"""Watcher proxy mixin for video material, cover thumbnails, and watched/surfed history queries."""

from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import datetime
from typing import Any

from hakimi_plugin_sdk.bili_common import BVID_RE, COVER_URL_RE, MAX_COVER_THUMB_BYTES

from .bili_automation import completed
from .bili_bridge_common import (
    _PUBLIC_DEGRADE_ERRORS,
    _REVOCATION_ERRORS,
    _RISK_CODES,
    _RPC_TRANSPORT_ERRORS,
    _facade_attr,
    _finite_float,
    _private_priority_visible,
)
from .models import Message, Video
from .roaming_logger import redact_public_summary
from .security import Rejected, clean_text, safe_output


class RemoteBiliWatcherHistoryMixin:
    """Video public material, cover thumbnails, and KV/legacy watched-history lookups."""

    async def _offline_watches(self) -> dict[str, dict]:
        # The remote plugin may stay online with yesterday's in-memory index.
        # Until it confirms saving these entries, read the sealed documents locally.
        async with self.store.lock:
            if not await self._table_exists("automation_bili_patrol"):
                return {}
            return completed(
                await self.store.all(
                    "SELECT bvid,created,status FROM automation_bili_patrol WHERE status='done'"
                )
            )

    async def _patrol_index(self, *, missing=None):
        extra = await self._offline_watches()
        index = await self._kv_get("watched_index", missing=missing)
        if extra:
            items = index.get("items") if isinstance(index, dict) else None
            return {"items": {**extra, **(items if isinstance(items, dict) else {})}}
        return index

    async def public_patrol_snapshot(
        self, *, now: float
    ) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
        """Read the remote plugin's local cache without RPC. None means no KV seed yet."""
        missing = object()
        raw_runs = await self._kv_get("recent_runs", missing=missing)
        runs = None if raw_runs is missing else []
        if isinstance(raw_runs, list):
            runs = []
            for row in raw_runs:
                if (
                    not isinstance(row, dict)
                    or (created := _finite_float(row.get("created"))) is None
                ):
                    continue
                run = {k: row.get(k) or "" for k in ("id", "day", "slot", "status", "reason")}
                run["created"] = created
                runs.append(run)
            runs.sort(key=lambda row: row["created"], reverse=True)
            runs = runs[:10]

        index = await self._patrol_index(missing=missing)
        if index is missing:
            return None, runs
        if not isinstance(index, dict) or not isinstance(index.get("items"), dict):
            return [], runs

        def public(meta: dict[str, Any]) -> bool:
            if "private_scope" in meta or "private_expires_at" in meta:
                if (
                    not meta.get("private_scope")
                    or _finite_float(meta.get("private_expires_at")) is None
                ):
                    return False
            return _private_priority_visible(meta, session_scope="", now=now)[0]

        eligible = {
            bv: item
            for bv, item in index["items"].items()
            if BVID_RE.fullmatch(bv)
            and isinstance(item, dict)
            and item.get("status") == "done"
            and item.get("has_summary", True)
            and public(item)
        }
        blocked = await self._active_private_priority_map(now)
        ordered = sorted(
            eligible.keys() - blocked.keys(),
            key=lambda bv: (_finite_float(eligible[bv].get("created")) or 0.0, bv),
            reverse=True,
        )
        # The index and documents are written separately. Recheck the document itself
        # and batch the bounded reads so a missing/corrupt document cannot cause N+1 RPCs.
        history = []
        for start in range(0, len(ordered), 15):
            batch = ordered[start : start + 15]
            keys = tuple(f"watched.{bv}" for bv in batch)
            slots = ",".join("?" for _ in keys)
            async with self.store.lock:
                rows = await self.store.all(
                    "SELECT state_key, payload FROM plugin_kv_state "
                    f"WHERE plugin_id='bilibili_surf' AND state_key IN ({slots})",
                    keys,
                )
            blobs = dict(rows)
            for bv, key in zip(batch, keys, strict=True):
                if key not in blobs:
                    continue
                try:
                    doc = self.store.vault.open(f"plugin-kv:bilibili_surf:{key}", blobs[key])
                except Exception:
                    continue
                if not isinstance(doc, dict) or doc.get("bvid", bv) != bv or not public(doc):
                    continue
                if not isinstance(doc.get("summary"), str) or not doc["summary"]:
                    continue
                created = _finite_float(doc.get("created")) or _finite_float(
                    eligible[bv].get("created")
                )
                history.append({"bvid": bv, "created": created or 0.0, "summary": doc["summary"]})
                if len(history) == 15:
                    return history, runs
        return history, runs

    async def public_material(
        self,
        video: Video | dict[str, Any] | str,
        guard: Callable[[], Any] | None = None,
        *,
        page: int = 1,
    ) -> dict[str, Any]:
        if isinstance(video, str):
            bvid = video.strip()
            title = ""
            description = ""
            video_payload: dict[str, Any] = {"bvid": bvid, "title": "", "description": ""}
        elif isinstance(video, dict):
            bvid = str(video.get("bvid") or "")
            title = str(video.get("title") or "")
            description = str(video.get("description") or "")
            video_payload = dict(video)
        else:
            bvid = video.bvid
            title = video.title
            description = video.description
            video_payload = video.model_dump(mode="json")

        page_num = (
            page
            if (not isinstance(page, bool) and isinstance(page, int) and 1 <= page <= 999)
            else 1
        )
        fallback: dict[str, Any] = {
            "bvid": bvid,
            "title": clean_text(title)[:150],
            "description": clean_text(description)[:1500],
            "duration": None,
            "subtitle_excerpt": "",
            "subtitle_complete": False,
            "subtitle_status": "unavailable",
            "hot_comments_unverified": [],
            "material_scope": "metadata_only",
        }
        if page_num > 1:
            fallback["page"] = page_num
        await self._check_guard(guard)
        proxy = self._online_proxy()
        if proxy is None:
            await self._check_guard(guard)
            fallback["material_error"] = "bilibili_unavailable"
            return fallback

        risk_codes = _facade_attr("_RISK_CODES", _RISK_CODES)
        revocation_errors = _facade_attr("_REVOCATION_ERRORS", _REVOCATION_ERRORS)
        public_degrade_errors = _facade_attr("_PUBLIC_DEGRADE_ERRORS", _PUBLIC_DEGRADE_ERRORS)
        try:
            rpc_params: dict[str, Any] = {"video": video_payload, "page": page_num}
            res = await proxy.call_raw_rpc(
                "bili.public_material",
                rpc_params,
                timeout=30.0,
            )
        except Rejected as exc:
            code = str(exc)
            if code in risk_codes or code == "bili_account_cooling_down":
                await self._sync_cooldown_from_store(default_risk=(code in risk_codes))
                raise
            if code in revocation_errors:
                raise
            if code in public_degrade_errors:
                await self._check_guard(guard)
                fallback["material_error"] = code
                return fallback
            raise

        await self._check_guard(guard)
        if not isinstance(res, dict):
            fallback["material_error"] = "bili_public_schema_changed"
            return fallback
        return dict(res)

    async def fetch_cover_thumbnail(self, cover_url: str) -> dict[str, Any] | None:
        """Fetch a bounded JPEG cover thumbnail via external `bilibili_surf` plugin."""
        if (
            not isinstance(cover_url, str)
            or ".." in cover_url
            or not COVER_URL_RE.fullmatch(cover_url)
        ):
            return None
        proxy = self._online_proxy()
        if proxy is None or not proxy.enabled:
            return None
        try:
            res = await proxy.call_raw_rpc("bili.cover_thumb", {"url": cover_url}, timeout=15.0)
        except (Rejected, TimeoutError, ValueError):
            return None
        candidate = res.get("thumbnail") if isinstance(res, dict) and "thumbnail" in res else res
        if not isinstance(candidate, dict) or candidate.get("mime_type") != "image/jpeg":
            return None
        n_bytes = candidate.get("bytes")
        data_b64 = candidate.get("data_b64")
        if (
            isinstance(n_bytes, bool)
            or not isinstance(n_bytes, int)
            or not (1 <= n_bytes <= MAX_COVER_THUMB_BYTES)
            or not isinstance(data_b64, str)
            or not data_b64
        ):
            return None
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except ValueError:
            return None
        if not (1 <= len(raw) <= MAX_COVER_THUMB_BYTES):
            return None
        return dict(candidate)

    async def _active_private_priority_map(self, current: float) -> dict[str, str]:
        async with self.store.lock:
            if not await self._table_exists("bili_private_share_priority"):
                return {}
            rows = await self.store.all(
                "SELECT bvid, session_scope FROM bili_private_share_priority WHERE expires_at>?",
                (current,),
            )
        return {str(r[0]): str(r[1]) for r in rows}

    async def _kv_actions_by_bvid(self, bvids: list[str]) -> dict[str, list[str]]:
        if not bvids:
            return {}
        wanted = set(bvids)
        grouped: dict[str, set[str]] = {}
        actions_log = await self._kv_get("actions_log")
        if isinstance(actions_log, list):
            for act in actions_log:
                if (
                    isinstance(act, dict)
                    and act.get("status") == "done"
                    and act.get("bvid") in wanted
                    and act.get("kind")
                ):
                    grouped.setdefault(str(act["bvid"]), set()).add(str(act["kind"]))
        watched_index = await self._kv_get("watched_index")
        if isinstance(watched_index, dict):
            items = watched_index.get("items")
            if isinstance(items, dict):
                for bv in bvids:
                    for kind in (items.get(bv) or {}).get("actions") or []:
                        grouped.setdefault(bv, set()).add(str(kind))
        return {k: sorted(v) for k, v in grouped.items()}

    async def _legacy_actions_by_bvid(self, bvids: list[str]) -> dict[str, list[str]]:
        if not bvids or not await self._table_exists("bili_actions"):
            return {}
        slots = ",".join("?" for _ in bvids)
        rows = await self.store.all(
            f"SELECT bvid, kind FROM bili_actions WHERE status='done' AND bvid IN ({slots})",
            tuple(bvids),
        )
        grouped: dict[str, set[str]] = {}
        for row in rows:
            grouped.setdefault(str(row[0]), set()).add(str(row[1]))
        return {k: sorted(v) for k, v in grouped.items()}

    async def _lookup_watched_fallback(
        self, bvid: str, *, message: Message | None, notes_limit: int, secrets: list[str]
    ) -> dict[str, Any] | None:
        redact_fn = _facade_attr("redact_public_summary", redact_public_summary)
        safe_out_fn = _facade_attr("safe_output", safe_output)
        now = self.clock()
        scope = (
            self.store.session_scope(message)
            if message is not None and message.kind == "private"
            else ""
        )
        prio_map = await self._active_private_priority_map(now)
        if bvid in prio_map and prio_map[bvid] != scope:
            return None

        watched_index = await self._kv_get("watched_index")
        item: dict[str, Any] | None = None
        if isinstance(watched_index, dict):
            items = watched_index.get("items")
            if isinstance(items, dict):
                raw_item = items.get(bvid)
                if isinstance(raw_item, dict):
                    if raw_item.get("status") != "done" or not raw_item.get("has_summary", True):
                        return None
                    item_visible, _ = _private_priority_visible(
                        raw_item, session_scope=scope, now=now
                    )
                    if not item_visible:
                        return None
                    item = raw_item
        doc = await self._kv_get(f"watched.{bvid}")
        if isinstance(doc, dict) and doc.get("summary"):
            doc_visible, _ = _private_priority_visible(doc, session_scope=scope, now=now)
            if not doc_visible:
                return None
            try:
                notes = redact_fn(safe_out_fn(str(doc["summary"]), secrets, limit=notes_limit))
            except Rejected:
                return None
            if not notes:
                return None
            created = (
                _finite_float(doc.get("created"))
                or (_finite_float(item.get("created")) if item else None)
                or 0.0
            )
            kv_acts = (await self._kv_actions_by_bvid([bvid])).get(bvid, [])
            doc_acts = [str(a) for a in (doc.get("actions") or [])]
            return {
                "already_watched_in_patrol": True,
                "watched_at": datetime.fromtimestamp(created, self.zone).strftime("%Y-%m-%d %H:%M"),
                "actions_taken": sorted(set([*kv_acts, *doc_acts])),
                "prior_patrol_notes": notes,
            }

        async with self.store.lock:
            if not await self._table_exists("bili_watched_history"):
                return None
            has_prio = await self._table_exists("bili_private_share_priority")
            if has_prio:
                row = await self.store.one(
                    "SELECT h.created, h.summary FROM bili_watched_history h "
                    "LEFT JOIN bili_private_share_priority p ON p.bvid=h.bvid AND p.expires_at>? "
                    "WHERE h.bvid=? AND h.status='done' AND h.summary IS NOT NULL "
                    "AND (p.bvid IS NULL OR p.session_scope=?)",
                    (now, bvid, scope),
                )
            else:
                row = await self.store.one(
                    "SELECT created, summary FROM bili_watched_history "
                    "WHERE bvid=? AND status='done' AND summary IS NOT NULL",
                    (bvid,),
                )
            if row is None:
                return None
            actions = (await self._legacy_actions_by_bvid([bvid])).get(bvid, [])
        try:
            raw_summary = self.store.vault.open("bili-learn:" + bvid, row[1])
            notes = redact_fn(safe_out_fn(str(raw_summary), secrets, limit=notes_limit))
        except Exception:
            return None
        if not notes:
            return None
        return {
            "already_watched_in_patrol": True,
            "watched_at": datetime.fromtimestamp(float(row[0]), self.zone).strftime(
                "%Y-%m-%d %H:%M"
            ),
            "actions_taken": actions,
            "prior_patrol_notes": notes,
        }

    async def lookup_watched(
        self, bvid: str, *, message: Message | None = None, limit: int = 360
    ) -> dict[str, Any] | None:
        if not isinstance(bvid, str) or not BVID_RE.fullmatch(bvid):
            return None
        notes_limit = min(1200, max(1, int(limit)))
        scope = (
            self.store.session_scope(message)
            if message is not None and message.kind == "private"
            else ""
        )
        prio_map = await self._active_private_priority_map(self.clock())
        if bvid in prio_map and prio_map[bvid] != scope:
            return None
        secrets = self._all_secrets()
        transport_errors = _facade_attr("_RPC_TRANSPORT_ERRORS", _RPC_TRANSPORT_ERRORS)
        redact_fn = _facade_attr("redact_public_summary", redact_public_summary)
        safe_out_fn = _facade_attr("safe_output", safe_output)
        proxy = self._online_proxy()
        if proxy is not None and bvid not in await self._offline_watches():
            try:
                res = await proxy.call_raw_rpc(
                    "bili.lookup_watched",
                    {"bvid": bvid, "limit": notes_limit, "session_scope": scope},
                )
            except Rejected as exc:
                if str(exc) in transport_errors:
                    return await self._lookup_watched_fallback(
                        bvid, message=message, notes_limit=notes_limit, secrets=secrets
                    )
                raise
            if not isinstance(res, dict) or not res.get("found"):
                return None
            entry = res.get("entry")
            if not isinstance(entry, dict):
                return None
            try:
                notes = redact_fn(
                    safe_out_fn(
                        str(entry.get("prior_patrol_notes") or ""),
                        secrets,
                        limit=notes_limit,
                    )
                )
            except Rejected:
                return None
            if not notes:
                return None
            return {
                "already_watched_in_patrol": True,
                "watched_at": str(entry.get("watched_at") or ""),
                "actions_taken": [str(a) for a in (entry.get("actions_taken") or [])],
                "prior_patrol_notes": notes,
            }

        return await self._lookup_watched_fallback(
            bvid, message=message, notes_limit=notes_limit, secrets=secrets
        )

    async def _recent_surfed_fallback(
        self,
        *,
        limit: int,
        max_age: float,
        current: float,
        message: Message | None,
        secrets: list[str],
    ) -> list[dict[str, Any]]:
        redact_fn = _facade_attr("redact_public_summary", redact_public_summary)
        safe_out_fn = _facade_attr("safe_output", safe_output)
        scope = (
            self.store.session_scope(message)
            if message is not None and message.kind == "private"
            else ""
        )
        prio_map = await self._active_private_priority_map(current)
        watched_index = await self._patrol_index()
        if isinstance(watched_index, dict) and isinstance(watched_index.get("items"), dict):
            eligible: list[tuple[str, dict[str, Any], bool]] = []
            for bv, item in watched_index["items"].items():
                if (
                    not isinstance(item, dict)
                    or item.get("status") != "done"
                    or not item.get("has_summary", True)
                    or (_finite_float(item.get("created")) or 0.0) < current - max_age
                ):
                    continue
                if bv in prio_map and prio_map[bv] != scope:
                    continue
                item_visible, item_prio = _private_priority_visible(
                    item, session_scope=scope, now=current
                )
                if not item_visible:
                    continue
                is_prio = item_prio or (bool(scope) and prio_map.get(bv) == scope)
                eligible.append((bv, item, is_prio))
            eligible.sort(
                key=lambda triple: (
                    1 if triple[2] else 0,
                    _finite_float(triple[1].get("created")) or 0.0,
                ),
                reverse=True,
            )
            actions_map = await self._kv_actions_by_bvid([bv for bv, _, _ in eligible[: limit * 2]])
            results: list[dict[str, Any]] = []
            for bv, item, _ in eligible:
                if len(results) >= limit:
                    break
                doc = await self._kv_get(f"watched.{bv}")
                if not isinstance(doc, dict) or not doc.get("summary"):
                    continue
                doc_visible, _ = _private_priority_visible(doc, session_scope=scope, now=current)
                if not doc_visible:
                    continue
                try:
                    notes = redact_fn(safe_out_fn(str(doc["summary"]), secrets, limit=220))
                except Rejected:
                    continue
                if not notes:
                    continue
                created = (
                    _finite_float(doc.get("created")) or _finite_float(item.get("created")) or 0.0
                )
                entry: dict[str, Any] = {
                    "bvid": bv,
                    "watched_at": datetime.fromtimestamp(created, self.zone).strftime(
                        "%m-%d %H:%M"
                    ),
                    "notes": notes,
                }
                doc_acts = [str(a) for a in (doc.get("actions") or [])]
                acts = sorted(set([*doc_acts, *actions_map.get(bv, [])]))
                if acts:
                    entry["actions"] = acts
                results.append(entry)
            return results

        async with self.store.lock:
            if not await self._table_exists("bili_watched_history"):
                return []
            has_prio = await self._table_exists("bili_private_share_priority")
            if has_prio:
                rows = await self.store.all(
                    "SELECT h.bvid, h.created, h.summary FROM bili_watched_history h "
                    "LEFT JOIN bili_private_share_priority p ON p.bvid=h.bvid AND p.expires_at>? "
                    "WHERE h.status='done' AND h.summary IS NOT NULL AND h.created>=? "
                    "AND (p.bvid IS NULL OR p.session_scope=?) "
                    "ORDER BY (p.bvid IS NOT NULL) DESC, h.created DESC LIMIT ?",
                    (current, current - max_age, scope, limit),
                )
            else:
                rows = await self.store.all(
                    "SELECT bvid, created, summary FROM bili_watched_history "
                    "WHERE status='done' AND summary IS NOT NULL AND created>=? "
                    "ORDER BY created DESC LIMIT ?",
                    (current - max_age, limit),
                )
            actions = await self._legacy_actions_by_bvid([str(r[0]) for r in rows])

        items_out: list[dict[str, Any]] = []
        for bvid_val, created, sealed in rows:
            bv = str(bvid_val)
            try:
                raw_summary = self.store.vault.open("bili-learn:" + bv, sealed)
                notes = redact_fn(safe_out_fn(str(raw_summary), secrets, limit=220))
            except Exception:
                continue
            if not notes:
                continue
            entry = {
                "bvid": bv,
                "watched_at": datetime.fromtimestamp(float(created), self.zone).strftime(
                    "%m-%d %H:%M"
                ),
                "notes": notes,
            }
            if actions.get(bv):
                entry["actions"] = actions[bv]
            items_out.append(entry)
        return items_out

    async def recent_surfed(
        self,
        *,
        limit: int = 4,
        max_age: float = 172800.0,
        now: float | None = None,
        message: Message | None = None,
    ) -> list[dict[str, Any]]:
        current = self.clock() if now is None else float(now)
        max_items = max(1, int(limit))
        scope = (
            self.store.session_scope(message)
            if message is not None and message.kind == "private"
            else ""
        )
        prio_map = await self._active_private_priority_map(current)
        secrets = self._all_secrets()
        transport_errors = _facade_attr("_RPC_TRANSPORT_ERRORS", _RPC_TRANSPORT_ERRORS)
        redact_fn = _facade_attr("redact_public_summary", redact_public_summary)
        safe_out_fn = _facade_attr("safe_output", safe_output)
        proxy = self._online_proxy()
        if proxy is not None and not await self._offline_watches():
            try:
                res = await proxy.call_raw_rpc(
                    "bili.recent_surfed",
                    {
                        "limit": max_items,
                        "max_age": float(max_age),
                        "now": current,
                        "session_scope": scope,
                    },
                )
            except Rejected as exc:
                if str(exc) in transport_errors:
                    return await self._recent_surfed_fallback(
                        limit=max_items,
                        max_age=float(max_age),
                        current=current,
                        message=message,
                        secrets=secrets,
                    )
                raise
            raw_items = res.get("items") if isinstance(res, dict) else None
            if not isinstance(raw_items, list):
                return []
            out: list[dict[str, Any]] = []
            for item in raw_items:
                if len(out) >= max_items:
                    break
                if not isinstance(item, dict):
                    continue
                bv = str(item.get("bvid") or "")
                if not BVID_RE.fullmatch(bv):
                    continue
                if bv in prio_map and prio_map[bv] != scope:
                    continue
                try:
                    notes = redact_fn(safe_out_fn(str(item.get("notes") or ""), secrets, limit=220))
                except Rejected:
                    continue
                if not notes:
                    continue
                cleaned: dict[str, Any] = {
                    "bvid": bv,
                    "watched_at": str(item.get("watched_at") or ""),
                    "notes": notes,
                }
                if isinstance(item.get("actions"), list) and item["actions"]:
                    cleaned["actions"] = [str(a) for a in item["actions"]]
                out.append(cleaned)
            return out

        return await self._recent_surfed_fallback(
            limit=max_items,
            max_age=float(max_age),
            current=current,
            message=message,
            secrets=secrets,
        )
