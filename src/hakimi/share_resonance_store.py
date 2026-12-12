"""Pending-share Vault persistence, unsealing, conflict checks, and remote sync mixin."""

from __future__ import annotations

import hmac
import uuid
from typing import Any

from .memory_client import MemoryServiceError
from .security import Rejected
from .share_resonance_schema import _facade_attr, _row_str, _seal_context, log


class _ShareResonanceStoreMixin:
    """Vault-sealed pending_shares persistence, conflict checks, unsealing, and remote sync."""

    # ------------------------------------------------------------------
    # Remote memory mirror sync
    # ------------------------------------------------------------------

    async def _sync_remote_pending_share(
        self,
        *,
        share_id: str,
        target_scope: str,
        is_owner: bool,
        impulse: float,
        novelty: float,
        topic_key: str,
        source_event_id: str,
        experience: dict[str, str],
        memories: list[dict[str, Any]],
        expires_at: float,
        created_at: float,
    ) -> None:
        mc = self._get_memory_client()
        if mc is None:
            return
        logger = _facade_attr("log", log)
        share_payload: dict[str, Any] = {
            "id": share_id,
            "dedupe_key": f"sr:{target_scope}:{topic_key or share_id}"[:128],
            "target_scope": target_scope[:256],
            "is_owner": bool(is_owner),
            "source": str(experience.get("source") or "")[:64],
            "event_type": str(experience.get("event_type") or "")[:64],
            "source_event_id": source_event_id[:128],
            "topic_key": topic_key[:128],
            "title": str(experience.get("title") or "")[:200],
            "summary": str(experience.get("summary") or "")[:600],
            "score": round(max(0.0, min(1.0, float(impulse))), 4),
            "novelty": round(max(0.0, min(1.0, float(novelty))), 4),
            "matched_memories": memories[:3],
            "payload": {"experience": experience},
            "expires_at": float(expires_at),
            "created_at": float(created_at),
        }
        try:
            if is_owner:
                owner_client = mc.owner_client(system_trusted=True) if mc.owner_enabled else None
                if owner_client is not None:
                    await owner_client.upsert_pending_share(share_payload)
            else:
                world_client = mc.world_client() if mc.world_enabled else None
                if world_client is not None:
                    await world_client.upsert_pending_share(share_payload)
        except (MemoryServiceError, PermissionError) as exc:
            logger.debug(
                "event=share_resonance_remote_upsert_failed is_owner=%s exc=%s",
                is_owner,
                type(exc).__name__,
            )

    async def _sync_remote_share_status(
        self,
        share_id: str,
        *,
        is_owner: bool,
        status: str,
        delivered_at: float | None = None,
    ) -> None:
        mc = self._get_memory_client()
        if mc is None:
            return
        logger = _facade_attr("log", log)
        try:
            if is_owner:
                owner_client = mc.owner_client(system_trusted=True) if mc.owner_enabled else None
                if owner_client is not None:
                    await owner_client.update_pending_share(
                        share_id, status=status, delivered_at=delivered_at
                    )
            else:
                world_client = mc.world_client() if mc.world_enabled else None
                if world_client is not None:
                    await world_client.update_pending_share(
                        share_id, status=status, delivered_at=delivered_at
                    )
        except (MemoryServiceError, PermissionError) as exc:
            logger.debug(
                "event=share_resonance_remote_status_failed is_owner=%s exc=%s",
                is_owner,
                type(exc).__name__,
            )

    # ------------------------------------------------------------------
    # Cross-audience topic/event conflict & active ticket guards
    # ------------------------------------------------------------------

    async def _is_world_news_shared_tx(
        self,
        *,
        source_event_id: str = "",
        source: str = "",
        ref: str = "",
    ) -> bool:
        ev_id = str(source_event_id or "").strip()
        src = str(source or "").strip()
        ref_val = str(ref or "").strip()
        if not ev_id and not (src and ref_val):
            return False
        has_news = await self.store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='world_news'"
        )
        if not has_news:
            return False
        conds: list[str] = []
        params: list[Any] = []
        if ev_id:
            conds.append("event_id=?")
            params.append(ev_id)
        if src and ref_val:
            conds.append("(source=? AND ref=?)")
            params.extend([src, ref_val])
        sql = (
            "SELECT 1 FROM world_news WHERE audience='' AND shared_at IS NOT NULL "
            f"AND ({' OR '.join(conds)}) LIMIT 1"
        )
        return (await self.store.one(sql, tuple(params))) is not None

    async def _has_topic_conflict_tx(
        self,
        topic_key: str,
        source_event_id: str,
        now: float,
        *,
        include_pending: bool = True,
        source: str = "",
        ref: str = "",
        exclude_share_id: str = "",
    ) -> bool:
        """Check global cross-audience (Owner + Groups) topic/event conflict and world_news."""
        if await self._is_world_news_shared_tx(
            source_event_id=source_event_id, source=source, ref=ref
        ):
            return True
        clauses: list[str] = []
        params: list[Any] = []
        cooldown_cutoff = now - max(0.0, float(self.config.group_topic_cooldown_seconds))
        if source_event_id:
            if include_pending:
                clauses.append(
                    "(source_event_id=? AND ("
                    "(status='pending' AND expires_at>?) OR status='delivered'))"
                )
                params.extend([source_event_id, now])
            else:
                clauses.append("(source_event_id=? AND status='delivered')")
                params.append(source_event_id)
        if topic_key:
            if include_pending:
                clauses.append(
                    "(topic_key=? AND ("
                    "(status='pending' AND expires_at>?) "
                    "OR (status='delivered' AND delivered_at IS NOT NULL AND delivered_at>=?)))"
                )
                params.extend([topic_key, now, cooldown_cutoff])
            else:
                clauses.append(
                    "(topic_key=? AND status='delivered' AND delivered_at IS NOT NULL "
                    "AND delivered_at>=?)"
                )
                params.extend([topic_key, cooldown_cutoff])
        if clauses:
            where_parts = [f"({' OR '.join(clauses)})"]
            if exclude_share_id:
                where_parts.append("id!=?")
                params.append(exclude_share_id)
            sql = f"SELECT 1 FROM pending_shares WHERE {' AND '.join(where_parts)} LIMIT 1"
            if (await self.store.one(sql, tuple(params))) is not None:
                return True
        if topic_key and ref:
            ref_where = ["topic_key=?", "status='delivered'"]
            ref_params: list[Any] = [topic_key]
            if exclude_share_id:
                ref_where.append("id!=?")
                ref_params.append(exclude_share_id)
            delivered_rows = await self.store.all(
                f"SELECT * FROM pending_shares WHERE {' AND '.join(ref_where)} "
                "ORDER BY delivered_at DESC LIMIT 4",
                tuple(ref_params),
            )
            for drow in delivered_rows:
                loaded = self._unseal_row(drow, expected_scope=str(drow["target_scope"]))
                if loaded is None:
                    continue
                old_ref = str((loaded.get("experience") or {}).get("ref") or "").strip()
                old_ev = str(loaded.get("source_event_id") or "").strip()
                has_distinct_ev = bool(source_event_id and old_ev and source_event_id != old_ev)
                if old_ref and old_ref == ref and not has_distinct_ev:
                    return True
        return False

    async def _has_group_topic_conflict_tx(
        self,
        topic_key: str,
        source_event_id: str,
        now: float,
        *,
        include_pending: bool = True,
    ) -> bool:
        """Backwards-compatible alias delegating to global cross-audience conflict check."""
        return await self._has_topic_conflict_tx(
            topic_key,
            source_event_id,
            now,
            include_pending=include_pending,
        )

    async def _has_other_active_ticket_tx(
        self,
        share_id: str,
        topic_key: str,
        source_event_id: str,
        now: float | None = None,
    ) -> bool:
        """Check whether any sibling share (Owner or Group) has an active intent ticket."""
        ts = self.clock() if now is None else float(now)
        match_conds: list[str] = []
        match_params: list[Any] = [share_id]
        if topic_key:
            match_conds.append("topic_key=?")
            match_params.append(topic_key)
        if source_event_id:
            match_conds.append("source_event_id=?")
            match_params.append(source_event_id)
        if not match_conds:
            return False
        has_intents = await self.store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduled_intents'"
        )
        if not has_intents:
            return False
        siblings = await self.store.all(
            "SELECT id FROM pending_shares WHERE status='pending' AND id!=? "
            f"AND ({' OR '.join(match_conds)})",
            tuple(match_params),
        )
        for sib in siblings:
            sib_key = f"resonance:{sib['id']}"
            hit = await self.store.one(
                "SELECT 1 FROM scheduled_intents WHERE "
                "(dedupe_key=? OR dedupe_key LIKE ?) "
                "AND (status IN ('done','uncertain') "
                "OR (status IN ('pending','executing') AND expire_at>?)) LIMIT 1",
                (sib_key, f"{sib_key}:%", ts),
            )
            if hit is not None:
                return True
        if source_event_id:
            self_key = f"resonance:{share_id}"
            direct_hit = await self.store.one(
                "SELECT 1 FROM scheduled_intents WHERE source_event_id=? "
                "AND (action_name='social.speak' OR action_name LIKE '%.speak') "
                "AND COALESCE(dedupe_key,'')!=? AND COALESCE(dedupe_key,'') NOT LIKE ? "
                "AND (status IN ('done','uncertain') "
                "OR (status IN ('pending','executing') AND expire_at>?)) LIMIT 1",
                (source_event_id, self_key, f"{self_key}:%", ts),
            )
            if direct_hit is not None:
                return True
        return False

    async def _has_other_group_active_ticket_tx(
        self,
        share_id: str,
        topic_key: str,
        source_event_id: str,
    ) -> bool:
        """Backwards-compatible alias delegating to global cross-audience ticket check."""
        return await self._has_other_active_ticket_tx(share_id, topic_key, source_event_id)

    # ------------------------------------------------------------------
    # Vault persistence & unsealing
    # ------------------------------------------------------------------

    async def _persist_pending_share_tx(
        self,
        *,
        target_scope: str,
        is_owner: bool,
        impulse: float,
        novelty: float,
        resolved_topic_key: str,
        source_event_id: str,
        ttl_seconds: float,
        experience: dict[str, str],
        memories: list[dict[str, Any]],
        now: float,
        has_explicit_topic: bool = False,
    ) -> tuple[str, float, bool, str]:
        """Insert or reuse a deduped Vault-sealed pending_share row inside an active transaction."""
        row_str_fn = _facade_attr("_row_str", _row_str)
        seal_ctx_fn = _facade_attr("_seal_context", _seal_context)
        uuid_mod = _facade_attr("uuid", uuid)

        dedupe_key = self.store.vault.digest(
            "share-resonance-dedupe", target_scope, resolved_topic_key
        )
        expires_at = now + ttl_seconds
        existing = await self.store.one(
            "SELECT * FROM pending_shares WHERE dedupe_key=?",
            (dedupe_key,),
        )
        if existing is not None:
            existing_id = str(existing["id"])
            existing_status = str(existing["status"])
            existing_expires = float(existing["expires_at"])
            existing_event_id = row_str_fn(existing, "source_event_id").strip()
            existing_delivered_at = (
                float(existing["delivered_at"]) if existing["delivered_at"] is not None else 0.0
            )
            if existing_status == "pending":
                if existing_expires > now:
                    return existing_id, existing_expires, False, "pending"
                await self.store.db.execute(
                    "UPDATE pending_shares SET status='expired', dedupe_key=NULL WHERE id=?",
                    (existing_id,),
                )
            elif existing_status == "expired":
                await self.store.db.execute(
                    "UPDATE pending_shares SET dedupe_key=NULL WHERE id=?",
                    (existing_id,),
                )
            elif existing_status == "dismissed":
                if source_event_id and existing_event_id == source_event_id:
                    return existing_id, existing_expires, False, "dismissed"
                if not source_event_id and existing_expires > now and experience.get("ref"):
                    unsealed = self._unseal_row(existing, expected_scope=target_scope)
                    old_ref = (
                        str((unsealed.get("experience") or {}).get("ref") or "")
                        if unsealed is not None
                        else ""
                    )
                    if old_ref and old_ref == experience.get("ref"):
                        return existing_id, existing_expires, False, "dismissed"
                await self.store.db.execute(
                    "UPDATE pending_shares SET dedupe_key=NULL WHERE id=?",
                    (existing_id,),
                )
            elif existing_status == "delivered":
                if source_event_id and existing_event_id == source_event_id:
                    return existing_id, existing_expires, False, "delivered"
                unsealed = self._unseal_row(existing, expected_scope=target_scope)
                old_ref = (
                    str((unsealed.get("experience") or {}).get("ref") or "")
                    if unsealed is not None
                    else ""
                )
                new_ref = str(experience.get("ref") or "")
                has_distinct_event_id = bool(
                    source_event_id and existing_event_id and source_event_id != existing_event_id
                )
                if old_ref and new_ref and old_ref == new_ref and not has_distinct_event_id:
                    return existing_id, existing_expires, False, "delivered"
                cooldown_cutoff = now - max(0.0, float(self.config.group_topic_cooldown_seconds))
                in_cooldown = (
                    existing_delivered_at > 0.0 and existing_delivered_at >= cooldown_cutoff
                )
                if in_cooldown:
                    return existing_id, existing_expires, False, "delivered"
                await self.store.db.execute(
                    "UPDATE pending_shares SET dedupe_key=NULL WHERE id=?",
                    (existing_id,),
                )

        share_id = uuid_mod.uuid4().hex
        payload = {
            "experience": experience,
            "memories": memories,
            "impulse": round(impulse, 4),
            "topic_key": resolved_topic_key,
            "source_event_id": source_event_id,
        }
        sealed = self.store.vault.seal(seal_ctx_fn(target_scope, share_id), payload)
        await self.store.db.execute(
            "INSERT INTO pending_shares("
            "id, dedupe_key, target_scope, is_owner, status, score, novelty, "
            "created_at, expires_at, delivered_at, topic_key, source_event_id, payload_blob"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                share_id,
                dedupe_key,
                target_scope,
                int(is_owner),
                "pending",
                round(impulse, 4),
                round(novelty, 4),
                now,
                expires_at,
                None,
                resolved_topic_key,
                source_event_id,
                sealed,
            ),
        )
        return share_id, expires_at, True, "pending"

    async def _persist_pending_share(
        self,
        *,
        target_scope: str,
        is_owner: bool,
        impulse: float,
        novelty: float,
        ref_or_digest: str = "",
        resolved_topic_key: str = "",
        source_event_id: str = "",
        ttl_seconds: float | None = None,
        experience: dict[str, str],
        memories: list[dict[str, Any]],
        now: float,
        has_explicit_topic: bool = False,
    ) -> tuple[str, float, bool, str]:
        """Insert or reuse a deduped Vault-sealed pending_share row."""
        topic = resolved_topic_key or self._resolve_topic_key("", fallback=ref_or_digest)
        ttl = (
            float(ttl_seconds)
            if ttl_seconds is not None and float(ttl_seconds) > 0.0
            else self.config.share_ttl_seconds
        )
        async with self.store.transaction():
            res = await self._persist_pending_share_tx(
                target_scope=target_scope,
                is_owner=is_owner,
                impulse=impulse,
                novelty=novelty,
                resolved_topic_key=topic,
                source_event_id=source_event_id,
                ttl_seconds=ttl,
                experience=experience,
                memories=memories,
                now=now,
                has_explicit_topic=has_explicit_topic,
            )
        share_id, expires_at, created, status = res
        if created and status == "pending":
            await self._sync_remote_pending_share(
                share_id=share_id,
                target_scope=target_scope,
                is_owner=is_owner,
                impulse=impulse,
                novelty=novelty,
                topic_key=topic,
                source_event_id=source_event_id,
                experience=experience,
                memories=memories,
                expires_at=expires_at,
                created_at=now,
            )
        return res

    def _unseal_row(self, row: Any, *, expected_scope: str) -> dict[str, Any] | None:
        hmac_mod = _facade_attr("hmac", hmac)
        seal_ctx_fn = _facade_attr("_seal_context", _seal_context)
        row_str_fn = _facade_attr("_row_str", _row_str)
        row_scope = str(row["target_scope"] or "")
        share_id = str(row["id"] or "")
        try:
            if not hmac_mod.compare_digest(
                row_scope.encode("utf-8"), expected_scope.encode("utf-8")
            ):
                return None
        except UnicodeEncodeError:
            return None
        try:
            payload = self.store.vault.open(
                seal_ctx_fn(expected_scope, share_id), row["payload_blob"]
            )
        except (Rejected, Exception):
            return None
        if not isinstance(payload, dict):
            return None
        topic_key = row_str_fn(row, "topic_key") or str(payload.get("topic_key") or "")
        source_event_id = row_str_fn(row, "source_event_id") or str(
            payload.get("source_event_id") or ""
        )
        return {
            "id": share_id,
            "target_scope": row_scope,
            "is_owner": bool(row["is_owner"]),
            "status": str(row["status"]),
            "score": float(row["score"]),
            "novelty": float(row["novelty"]),
            "created_at": float(row["created_at"]),
            "expires_at": float(row["expires_at"]),
            "delivered_at": float(row["delivered_at"]) if row["delivered_at"] is not None else None,
            "topic_key": topic_key,
            "source_event_id": source_event_id,
            "experience": dict(payload.get("experience") or {}),
            "memories": list(payload.get("memories") or []),
        }
