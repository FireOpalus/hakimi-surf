"""Pending-share recall, verified load, delivery/dismissal, admin status, and pruning mixin."""

from __future__ import annotations

import hmac
import time
from typing import Any

from .modules.base import sanitize_sensor_text
from .security import redact_secrets
from .share_resonance_schema import (
    _facade_attr,
    _is_recent_ts,
    _remember_bounded_ts,
    _row_str,
)


class _ShareResonanceLifecycleMixin:
    """Context recall, scope-verified load, delivery/dismissal, observability, and pruning."""

    async def pending_for_context(
        self,
        target_scope: str,
        *,
        limit: int = 2,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return warm unshared thoughts scoped strictly to target_scope for natural chat recall."""
        await self._ensure_ready()
        scope = str(target_scope or "").strip()
        if not scope:
            return []
        ts = self.clock() if now is None else float(now)
        bounded_limit = max(1, min(int(limit), 5))
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT * FROM pending_shares WHERE target_scope=? AND status='pending' "
                "AND expires_at>? ORDER BY score DESC, created_at DESC LIMIT ?",
                (scope, ts, bounded_limit),
            )
        items: list[dict[str, Any]] = []
        for row in rows:
            loaded = self._unseal_row(row, expected_scope=scope)
            if loaded is not None and self._can_redistribute(loaded["experience"]):
                items.append(loaded)
        return items

    async def load_share_for_scope(
        self,
        share_id: str,
        expected_scope: str,
        *,
        now: float | None = None,
        include_delivered: bool = False,
    ) -> dict[str, Any] | None:
        """Strictly verify target_scope matches before unsealing and returning a share bundle."""
        await self._ensure_ready()
        hmac_mod = _facade_attr("hmac", hmac)
        time_mod = _facade_attr("time", time)
        remember_ts_fn = _facade_attr("_remember_bounded_ts", _remember_bounded_ts)
        sid = str(share_id or "").strip()
        scope = str(expected_scope or "").strip()
        if not sid or not scope:
            return None
        ts = self.clock() if now is None else float(now)
        async with self.store.lock:
            row = await self.store.one("SELECT * FROM pending_shares WHERE id=?", (sid,))
        if row is None:
            return None
        row_scope = str(row["target_scope"] or "")
        try:
            if not hmac_mod.compare_digest(row_scope.encode("utf-8"), scope.encode("utf-8")):
                return None
        except UnicodeEncodeError:
            return None
        if not include_delivered and str(row["status"]) != "pending":
            return None
        if not include_delivered and float(row["expires_at"]) <= ts:
            return None
        loaded = self._unseal_row(row, expected_scope=scope)
        if loaded is not None and not self._can_redistribute(loaded["experience"]):
            return None
        if loaded is not None and not include_delivered and loaded["status"] == "pending":
            exp = loaded.get("experience") or {}
            async with self.store.lock:
                already_shared = await self._has_topic_conflict_tx(
                    str(loaded.get("topic_key") or "").strip(),
                    str(loaded.get("source_event_id") or "").strip(),
                    ts,
                    include_pending=False,
                    source=str(exp.get("source") or "").strip(),
                    ref=str(exp.get("ref") or "").strip(),
                    exclude_share_id=sid,
                )
            if already_shared:
                async with self.store.transaction():
                    await self.store.db.execute(
                        "UPDATE pending_shares SET status='dismissed' "
                        "WHERE id=? AND status='pending'",
                        (sid,),
                    )
                await self._sync_remote_share_status(
                    sid, is_owner=bool(row["is_owner"]), status="dismissed"
                )
                return None
            remember_ts_fn(self._in_flight_loaded, sid, time_mod.monotonic())
        return loaded

    async def mark_delivered(self, share_id: str, *, now: float | None = None) -> bool:
        """Mark delivered, cascade-dismiss sibling shares across all audiences, update cooldown."""
        await self._ensure_ready()
        time_mod = _facade_attr("time", time)
        is_recent_fn = _facade_attr("_is_recent_ts", _is_recent_ts)
        row_str_fn = _facade_attr("_row_str", _row_str)
        sid = str(share_id or "").strip()
        if not sid:
            return False
        ts = self.clock() if now is None else float(now)
        mono = time_mod.monotonic()
        allow_in_flight_dismissed = is_recent_fn(
            self._in_flight_loaded, sid, mono
        ) and is_recent_fn(self._recently_dismissed_by_event, sid, mono)
        async with self.store.transaction():
            row = await self.store.one(
                "SELECT target_scope, is_owner, status, delivered_at, topic_key, source_event_id "
                "FROM pending_shares WHERE id=?",
                (sid,),
            )
            if row is None:
                return False
            row_status = str(row["status"])
            if row_status == "pending":
                cur = await self.store.db.execute(
                    "UPDATE pending_shares SET status='delivered', delivered_at=? "
                    "WHERE id=? AND status='pending'",
                    (ts, sid),
                )
            elif (
                row_status == "dismissed"
                and row["delivered_at"] is None
                and allow_in_flight_dismissed
            ):
                cur = await self.store.db.execute(
                    "UPDATE pending_shares SET status='delivered', delivered_at=? "
                    "WHERE id=? AND status='dismissed' AND delivered_at IS NULL",
                    (ts, sid),
                )
            else:
                return False
            if not cur.rowcount:
                return False

            scope = str(row["target_scope"])
            row_is_owner = bool(row["is_owner"])
            row_topic_key = row_str_fn(row, "topic_key").strip()
            row_event_id = row_str_fn(row, "source_event_id").strip()

            # Cascade-dismiss any sibling pending rows (Owner or Group) for the same topic/event.
            dismissed_siblings: list[tuple[str, bool]] = []
            if row_topic_key or row_event_id:
                conds: list[str] = []
                params: list[Any] = [sid]
                if row_topic_key:
                    conds.append("topic_key=?")
                    params.append(row_topic_key)
                if row_event_id:
                    conds.append("source_event_id=?")
                    params.append(row_event_id)
                sib_rows = await self.store.all(
                    "SELECT id, is_owner FROM pending_shares "
                    "WHERE status='pending' AND id!=? AND (" + " OR ".join(conds) + ")",
                    tuple(params),
                )
                dismissed_siblings = [(str(r["id"]), bool(r["is_owner"])) for r in sib_rows]
                await self.store.db.execute(
                    "UPDATE pending_shares SET status='dismissed' "
                    "WHERE status='pending' AND id!=? AND (" + " OR ".join(conds) + ")",
                    tuple(params),
                )

            await self.store.db.execute(
                "INSERT INTO share_engagement("
                "target_scope, last_shared_at, last_engaged_at, "
                "streak, ignore_streak, boost, updated_at"
                ") VALUES (?, ?, 0.0, 0, 0, 0.0, ?) "
                "ON CONFLICT(target_scope) DO UPDATE SET "
                "last_shared_at=MAX(share_engagement.last_shared_at, excluded.last_shared_at), "
                "updated_at=MAX(share_engagement.updated_at, excluded.updated_at)",
                (scope, ts, ts),
            )
        self._in_flight_loaded.pop(sid, None)
        self._recently_dismissed_by_event.pop(sid, None)
        await self._sync_remote_share_status(
            sid, is_owner=row_is_owner, status="delivered", delivered_at=ts
        )
        for sib_id, sib_owner in dismissed_siblings:
            await self._sync_remote_share_status(sib_id, is_owner=sib_owner, status="dismissed")
        return True

    async def dismiss_group_shares_for_event(
        self,
        *,
        source_event_id: str = "",
        topic_key: str = "",
        source: str = "",
        ref: str = "",
        title: str = "",
        now: float | None = None,
        include_owner: bool = True,
    ) -> int:
        """Dismiss active pending_shares (cross-audience by default) for a shared world event."""
        await self._ensure_ready()
        redact_fn = _facade_attr("redact_secrets", redact_secrets)
        sanitize_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)
        row_str_fn = _facade_attr("_row_str", _row_str)
        time_mod = _facade_attr("time", time)
        remember_ts_fn = _facade_attr("_remember_bounded_ts", _remember_bounded_ts)
        ts = self.clock() if now is None else float(now)

        raw_event_id = str(source_event_id or "").strip()
        clean_event_id = self._clean_source_event_id(raw_event_id)
        event_id_candidates = {val for val in (raw_event_id, clean_event_id) if val}

        raw_topic = str(topic_key or "").strip()
        topic_candidates: set[str] = set()
        if raw_topic:
            topic_candidates.add(raw_topic)
            topic_candidates.add(self.store.vault.digest("share-resonance-topic", raw_topic))
            resolved_t = self._resolve_topic_key(raw_topic)
            if resolved_t:
                topic_candidates.add(resolved_t)

        def _norm_variants(raw: str, max_tokens: int) -> set[str]:
            stripped = str(raw or "").strip()
            if not stripped:
                return set()
            scrubbed = redact_fn(stripped, self.s, neutralize_role_tags=True)
            cleaned = sanitize_fn(scrubbed, self.s, max_tokens=max_tokens).strip()
            return {val for val in (stripped, cleaned) if val}

        src_candidates = _norm_variants(source, 16)
        ref_candidates = _norm_variants(ref, 32)
        title_candidates = _norm_variants(title, 48)

        if not (event_id_candidates or topic_candidates or ref_candidates or title_candidates):
            return 0

        scope_filter = "" if include_owner else "is_owner=0 AND "
        async with self.store.lock:
            rows = await self.store.all(
                f"SELECT * FROM pending_shares "
                f"WHERE {scope_filter}status='pending' AND expires_at>?",
                (ts,),
            )
        if not rows:
            return 0

        matched_ids: list[str] = []
        need_payload_check = bool(ref_candidates or title_candidates)
        for row in rows:
            sid = str(row["id"])
            row_event_id = row_str_fn(row, "source_event_id").strip()
            row_topic_key = row_str_fn(row, "topic_key").strip()
            if (row_event_id and row_event_id in event_id_candidates) or (
                row_topic_key and row_topic_key in topic_candidates
            ):
                matched_ids.append(sid)
                continue
            if not (
                need_payload_check
                or (event_id_candidates and not row_event_id)
                or (topic_candidates and not row_topic_key)
            ):
                continue
            loaded = self._unseal_row(row, expected_scope=str(row["target_scope"]))
            if loaded is None:
                continue
            if (loaded["source_event_id"] and loaded["source_event_id"] in event_id_candidates) or (
                loaded["topic_key"] and loaded["topic_key"] in topic_candidates
            ):
                matched_ids.append(sid)
                continue
            exp = loaded.get("experience") or {}
            exp_source = str(exp.get("source") or "").strip()
            exp_ref = str(exp.get("ref") or "").strip()
            exp_title = str(exp.get("title") or "").strip()
            source_ok = not src_candidates or exp_source in src_candidates
            if source_ok and (
                (ref_candidates and exp_ref in ref_candidates)
                or (title_candidates and exp_title in title_candidates)
                or (event_id_candidates and exp_ref in event_id_candidates)
            ):
                matched_ids.append(sid)

        if not matched_ids:
            return 0

        actually_dismissed: list[tuple[str, bool]] = []
        async with self.store.transaction():
            placeholders = ",".join("?" for _ in matched_ids)
            still_pending = await self.store.all(
                f"SELECT id, is_owner FROM pending_shares "
                f"WHERE {scope_filter}status='pending' AND expires_at>? "
                f"AND id IN ({placeholders})",
                (ts, *matched_ids),
            )
            actually_dismissed = [(str(r["id"]), bool(r["is_owner"])) for r in still_pending]
            if not actually_dismissed:
                return 0
            dismissed_ids = [sid for sid, _ in actually_dismissed]
            upd_placeholders = ",".join("?" for _ in dismissed_ids)
            cur = await self.store.db.execute(
                f"UPDATE pending_shares SET status='dismissed' "
                f"WHERE {scope_filter}status='pending' AND expires_at>? "
                f"AND id IN ({upd_placeholders})",
                (ts, *dismissed_ids),
            )
            updated = max(0, int(cur.rowcount or 0))

        if updated > 0:
            mono = time_mod.monotonic()
            for sid, is_owner_row in actually_dismissed:
                remember_ts_fn(self._recently_dismissed_by_event, sid, mono)
                await self._sync_remote_share_status(sid, is_owner=is_owner_row, status="dismissed")
        return updated

    dismiss_shares_for_event = dismiss_group_shares_for_event

    async def admin_status(self, *, now: float | None = None) -> dict[str, Any]:
        """Return display-safe non-secret counts for admin observability."""
        engine = getattr(self.service, "life_engine", None)
        cfg = getattr(engine, "config", None) if engine is not None else None
        enabled = bool(getattr(cfg, "resonance_enabled", True))
        if not self.ready:
            return {
                "enabled": enabled,
                "ready": False,
                "pending_count": 0,
                "owner_pending_count": 0,
                "group_pending_count": 0,
                "delivered_count": 0,
                "tracked_scopes": 0,
                "positive_streak_scopes": 0,
                "backoff_scopes": 0,
            }
        ts = self.clock() if now is None else float(now)
        async with self.store.lock:
            pending_row = await self.store.one(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN is_owner=1 THEN 1 ELSE 0 END), 0) AS owner_n, "
                "COALESCE(SUM(CASE WHEN is_owner=0 THEN 1 ELSE 0 END), 0) AS group_n "
                "FROM pending_shares WHERE status='pending' AND expires_at>?",
                (ts,),
            )
            delivered_row = await self.store.one(
                "SELECT COUNT(*) FROM pending_shares WHERE status='delivered'"
            )
            eng_row = await self.store.one(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN streak>0 THEN 1 ELSE 0 END), 0) AS pos_n, "
                "COALESCE(SUM(CASE WHEN ignore_streak>0 THEN 1 ELSE 0 END), 0) AS neg_n "
                "FROM share_engagement"
            )
        return {
            "enabled": enabled,
            "ready": True,
            "pending_count": int(pending_row["total"] or 0) if pending_row else 0,
            "owner_pending_count": int(pending_row["owner_n"] or 0) if pending_row else 0,
            "group_pending_count": int(pending_row["group_n"] or 0) if pending_row else 0,
            "delivered_count": int(delivered_row[0] or 0) if delivered_row else 0,
            "tracked_scopes": int(eng_row["total"] or 0) if eng_row else 0,
            "positive_streak_scopes": int(eng_row["pos_n"] or 0) if eng_row else 0,
            "backoff_scopes": int(eng_row["neg_n"] or 0) if eng_row else 0,
        }

    async def prune(self, now: float | None = None, *, retention_days: int = 7) -> int:
        """Expire overdue pending shares and remove old terminal rows (0-QPS write-free)."""
        await self._ensure_ready()
        ts = self.clock() if now is None else float(now)
        cutoff = ts - max(1, int(retention_days)) * 86400.0
        async with self.store.lock:
            has_work = bool(
                await self.store.one(
                    "SELECT 1 FROM pending_shares WHERE "
                    "(status='pending' AND expires_at<=?) "
                    "OR (status!='pending' AND COALESCE(delivered_at, expires_at)<?) LIMIT 1",
                    (ts, cutoff),
                )
            )
        if not has_work:
            return 0
        async with self.store.transaction():
            await self.store.db.execute(
                "UPDATE pending_shares SET status='expired' "
                "WHERE status='pending' AND expires_at<=?",
                (ts,),
            )
            cur = await self.store.db.execute(
                "DELETE FROM pending_shares "
                "WHERE status!='pending' AND COALESCE(delivered_at, expires_at)<?",
                (cutoff,),
            )
            return max(0, int(cur.rowcount or 0))
