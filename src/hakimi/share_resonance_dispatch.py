"""Core experience probing and due-share promotion orchestration mixin."""

from __future__ import annotations

import asyncio
from typing import Any

from .memory_client import MemoryServiceError
from .models import Message
from .share_resonance_schema import _clamp01, _facade_attr
from .social import is_verified_owner_scope
from .social_speak import resolve_social_message


class _ShareResonanceDispatchMixin:
    """High-level public-experience scoring/ranking and due-share promotion workflows."""

    async def on_public_experience(
        self,
        *,
        source: str,
        event_type: str,
        title: str,
        summary: str,
        ref: str = "",
        novelty: float = 0.5,
        now: float | None = None,
        topic_key: str = "",
        source_event_id: str = "",
        ttl_seconds: float | None = None,
        lexical_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Probe Owner & Groups one-way and pick unified Top-K (default Top-1) target per topic."""
        await self._ensure_ready()
        clamp01_fn = _facade_attr("_clamp01", _clamp01)
        ts = self.clock() if now is None else float(now)
        engine = getattr(self.service, "life_engine", None)
        if engine is not None and not getattr(engine.config, "resonance_enabled", True):
            return []

        experience = self._sanitize_experience(
            source=source, event_type=event_type, title=title, summary=summary, ref=ref
        )
        if not self._can_redistribute(experience):
            return []
        query_text = " ".join(
            part for part in (experience["title"], experience["summary"]) if part
        ).strip()
        if not query_text:
            return []

        mc = self._get_memory_client()
        if mc is not None and mc.world_enabled and (world_client := mc.world_client()) is not None:
            try:
                await world_client.record_world_event(
                    source=experience["source"] or "hakimi_surf",
                    event_type=experience["event_type"] or "public_experience",
                    topic=experience["title"] or experience["event_type"] or "experience",
                    summary=experience["summary"] or experience["title"],
                    metadata={"ref": experience["ref"], "source_event_id": source_event_id},
                    dedupe_key=(
                        f"we:{experience['source']}:{source_event_id}" if source_event_id else None
                    ),
                    now=ts,
                )
            except MemoryServiceError:
                pass

        norm_novelty = clamp01_fn(novelty, 0.5)
        ref_or_digest = (
            f"{experience['source']}:{experience['ref']}"
            if experience["ref"]
            else self.store.vault.digest(
                "share-exp",
                experience["source"],
                experience["event_type"],
                experience["title"],
                experience["summary"],
            )
        )
        clean_topic_input = self._clean_topic_text(topic_key)
        resolved_topic_key = self._resolve_topic_key(topic_key, fallback=ref_or_digest)
        clean_source_event_id = self._clean_source_event_id(source_event_id)
        resolved_ttl = self._resolve_ttl_seconds(norm_novelty, ttl_seconds)

        max_total_targets = max(0, int(self.config.max_targets_per_topic))
        max_group_targets = max(0, int(self.config.max_group_targets_per_topic))
        if max_total_targets <= 0:
            return []

        async with self.store.lock:
            has_conflict = await self._has_topic_conflict_tx(
                resolved_topic_key,
                clean_source_event_id,
                ts,
                include_pending=True,
                source=experience["source"],
                ref=experience["ref"],
            )
        if has_conflict:
            return []

        # Compute ONE semantic query vector across all target probes (None = lexical fallback).
        query_vector = None if lexical_only else await self._embed_query(query_text)

        owner_target_pair = self._resolve_owner_target(ts)
        group_target_pairs = self._resolve_group_targets(ts)

        candidates: list[tuple[str, Message, bool]] = []
        if owner_target_pair is not None:
            candidates.append((owner_target_pair[0], owner_target_pair[1], True))
        if max_group_targets > 0:
            for g_scope, g_msg in group_target_pairs:
                candidates.append((g_scope, g_msg, False))

        if not candidates:
            return []

        async def _probe_and_score(
            target_scope: str, target_msg: Message, is_owner: bool
        ) -> dict[str, Any] | None:
            if is_owner:
                memories = await self._probe_owner_target(
                    target_scope, target_msg, query_text, query_vector, ts
                )
            else:
                memories = await self._probe_group_target(
                    target_scope, target_msg, query_text, query_vector, ts
                )
            if not memories:
                return None

            best_score = max(float(m["score"]) for m in memories)
            if best_score <= 0.0:
                return None

            async with self.store.transaction():
                engagement = await self._apply_lazy_ignore_tx(target_scope, ts)

            cfg = self.config
            impulse = (
                cfg.resonance_weight * best_score
                + cfg.novelty_weight * norm_novelty
                + float(engagement["boost"])
            )
            threshold = cfg.owner_threshold if is_owner else cfg.group_threshold
            if impulse < threshold:
                return None

            return {
                "target_scope": target_scope,
                "target_msg": target_msg,
                "is_owner": is_owner,
                "memories": memories,
                "best_score": best_score,
                "engagement": engagement,
                "impulse": impulse,
                "margin": impulse - threshold,
            }

        probed = await asyncio.gather(
            *(_probe_and_score(scope, msg, is_owner) for scope, msg, is_owner in candidates)
        )
        qualified = [item for item in probed if item is not None]
        if not qualified:
            return []

        for item in qualified:
            can_now, block_reason = await self._can_receive_now(
                item["target_scope"],
                item["target_msg"],
                is_owner=bool(item["is_owner"]),
                engagement=item["engagement"],
                now=ts,
            )
            item["can_now"] = can_now
            item["block_reason"] = block_reason

        qualified.sort(
            key=lambda item: (
                -int(bool(item["can_now"])),
                -round(float(item["margin"]), 6),
                -round(float(item["best_score"]), 6),
                -int(bool(item["is_owner"])),
                str(item["target_scope"]),
            )
        )

        winners: list[dict[str, Any]] = []
        group_count = 0
        for item in qualified:
            if len(winners) >= max_total_targets:
                break
            if not item["is_owner"]:
                if group_count >= max_group_targets:
                    continue
                group_count += 1
            winners.append(item)

        if not winners:
            return []

        persisted_winners: list[tuple[dict[str, Any], str, float, bool, str]] = []
        async with self.store.transaction():
            # Atomic re-check guards concurrent on_public_experience tasks on same topic/event.
            if not await self._has_topic_conflict_tx(
                resolved_topic_key,
                clean_source_event_id,
                ts,
                include_pending=True,
                source=experience["source"],
                ref=experience["ref"],
            ):
                for item in winners:
                    (
                        share_id,
                        expires_at,
                        created,
                        existing_status,
                    ) = await self._persist_pending_share_tx(
                        target_scope=item["target_scope"],
                        is_owner=bool(item["is_owner"]),
                        impulse=item["impulse"],
                        novelty=norm_novelty,
                        resolved_topic_key=resolved_topic_key,
                        source_event_id=clean_source_event_id,
                        ttl_seconds=resolved_ttl,
                        experience=experience,
                        memories=item["memories"],
                        now=ts,
                        has_explicit_topic=bool(clean_topic_input),
                    )
                    persisted_winners.append((item, share_id, expires_at, created, existing_status))

        final_results: list[dict[str, Any]] = []
        for item, share_id, expires_at, created, existing_status in persisted_winners:
            target_scope = item["target_scope"]
            target_msg = item["target_msg"]
            is_owner = bool(item["is_owner"])
            engagement = item["engagement"]
            impulse = item["impulse"]
            best_score = item["best_score"]
            memories = item["memories"]
            can_now = bool(item["can_now"])
            block_reason = str(item["block_reason"])
            intent_id: str | None = None
            enqueued = False
            if existing_status != "pending" or expires_at <= ts:
                block_reason = (
                    f"already_{existing_status}" if existing_status != "pending" else "expired"
                )
            elif can_now:
                intent_id = await self._enqueue_share_ticket(
                    share_id=share_id,
                    target_scope=target_scope,
                    target_msg=target_msg,
                    is_owner=is_owner,
                    experience=experience,
                    expires_at=expires_at,
                    now=ts,
                    source_event_id=clean_source_event_id,
                )
                enqueued = intent_id is not None
                if not enqueued:
                    block_reason = "enqueue_rejected"

            final_results.append(
                {
                    "share_id": share_id,
                    "target_scope": target_scope,
                    "is_owner": is_owner,
                    "topic_key": resolved_topic_key,
                    "source_event_id": clean_source_event_id,
                    "score": round(impulse, 4),
                    "best_resonance": round(best_score, 4),
                    "novelty": round(norm_novelty, 4),
                    "boost": round(float(engagement["boost"]), 4),
                    "created": created,
                    "enqueued": enqueued,
                    "intent_id": intent_id,
                    "queued_reason": "" if enqueued else block_reason,
                    "memory_count": len(memories),
                }
            )

        return final_results

    async def pop_due_shares(
        self,
        target_scope: str | None = None,
        now: float | None = None,
        *,
        limit: int = 2,
    ) -> list[dict[str, Any]]:
        """Promote warm pending shares into immediate tickets once their target can receive."""
        await self._ensure_ready()
        is_owner_fn = _facade_attr("is_verified_owner_scope", is_verified_owner_scope)
        resolve_msg_fn = _facade_attr("resolve_social_message", resolve_social_message)
        ts = self.clock() if now is None else float(now)
        bounded_limit = max(1, min(int(limit), 10))
        async with self.store.lock:
            has_expired = (
                await self.store.one(
                    "SELECT 1 FROM pending_shares WHERE status='pending' AND expires_at<=? LIMIT 1",
                    (ts,),
                )
                is not None
            )
        if has_expired:
            async with self.store.transaction():
                await self.store.db.execute(
                    "UPDATE pending_shares SET status='expired' "
                    "WHERE status='pending' AND expires_at<=?",
                    (ts,),
                )
        async with self.store.lock:
            if target_scope is not None:
                rows = await self.store.all(
                    "SELECT * FROM pending_shares WHERE target_scope=? AND status='pending' "
                    "AND expires_at>? ORDER BY score DESC, created_at DESC LIMIT ?",
                    (target_scope, ts, max(bounded_limit * 2, 10)),
                )
            else:
                rows = await self.store.all(
                    "SELECT * FROM pending_shares WHERE status='pending' AND expires_at>? "
                    "ORDER BY is_owner DESC, score DESC, created_at DESC LIMIT ?",
                    (ts, max(bounded_limit * 4, 20)),
                )

        promoted: list[dict[str, Any]] = []
        handled_scopes: set[str] = set()
        blocked_scopes: set[str] = set()
        promoted_topics: set[str] = set()
        promoted_events: set[str] = set()
        stale_share_ids: list[str] = []
        modules = getattr(self.service, "modules", None)

        for row in rows:
            if len(promoted) >= bounded_limit:
                break
            scope = str(row["target_scope"])
            if scope in handled_scopes:
                continue
            is_owner = bool(row["is_owner"])
            row_id = str(row["id"])
            loaded = self._unseal_row(row, expected_scope=scope)
            if loaded is None:
                continue
            row_topic_key = str(loaded.get("topic_key") or "").strip()
            row_event_id = str(loaded.get("source_event_id") or "").strip()
            exp = loaded.get("experience") or {}
            if not self._can_redistribute(exp):
                stale_share_ids.append(row_id)
                continue
            exp_source = str(exp.get("source") or "").strip()
            exp_ref = str(exp.get("ref") or "").strip()

            if (row_topic_key and row_topic_key in promoted_topics) or (
                row_event_id and row_event_id in promoted_events
            ):
                continue
            if row_topic_key or row_event_id or (exp_source and exp_ref):
                async with self.store.lock:
                    already_delivered = await self._has_topic_conflict_tx(
                        row_topic_key,
                        row_event_id,
                        ts,
                        include_pending=False,
                        source=exp_source,
                        ref=exp_ref,
                        exclude_share_id=row_id,
                    )
                    sibling_active = (
                        False
                        if already_delivered
                        else await self._has_other_active_ticket_tx(
                            row_id,
                            row_topic_key,
                            row_event_id,
                            now=ts,
                        )
                    )
                if already_delivered:
                    stale_share_ids.append(row_id)
                    continue
                if sibling_active:
                    continue

            if scope in blocked_scopes:
                continue

            if is_owner and not is_owner_fn(scope, self.s, include_inactive=(modules is None)):
                continue
            target_msg = (
                resolve_msg_fn(self.service, scope, event_id=f"res:due:{row['id']}", created_at=ts)
                if modules is not None
                else self._fallback_message_for_scope(scope, is_owner=is_owner, now=ts)
            )
            if target_msg is None:
                blocked_scopes.add(scope)
                continue
            if not is_owner and target_msg.kind != "group":
                continue
            if is_owner and target_msg.kind != "private":
                continue

            async with self.store.transaction():
                engagement = await self._apply_lazy_ignore_tx(scope, ts)

            can_now, _ = await self._can_receive_now(
                scope, target_msg, is_owner=is_owner, engagement=engagement, now=ts
            )
            if not can_now:
                blocked_scopes.add(scope)
                continue

            base_key = f"resonance:{loaded['id']}"
            async with self.store.lock:
                has_intents = await self.store.one(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduled_intents'"
                )
                active_ticket = (
                    await self.store.one(
                        "SELECT 1 FROM scheduled_intents WHERE "
                        "(dedupe_key=? OR dedupe_key LIKE ?) "
                        "AND status IN ('pending','executing','done','uncertain') LIMIT 1",
                        (base_key, f"{base_key}:%"),
                    )
                    if has_intents
                    else None
                )
                prior_terminal = (
                    await self.store.one(
                        "SELECT 1 FROM scheduled_intents WHERE dedupe_key=? LIMIT 1",
                        (base_key,),
                    )
                    if has_intents and active_ticket is None
                    else None
                )
            if active_ticket is not None:
                continue
            ticket_dedupe = f"{base_key}:pop:{int(ts)}" if prior_terminal is not None else base_key

            intent_id = await self._enqueue_share_ticket(
                share_id=loaded["id"],
                target_scope=scope,
                target_msg=target_msg,
                is_owner=is_owner,
                experience=loaded["experience"],
                expires_at=loaded["expires_at"],
                now=ts,
                source_event_id=row_event_id,
                dedupe_key=ticket_dedupe,
            )
            if intent_id is not None:
                handled_scopes.add(scope)
                if row_topic_key:
                    promoted_topics.add(row_topic_key)
                if row_event_id:
                    promoted_events.add(row_event_id)
                promoted.append({**loaded, "intent_id": intent_id, "enqueued": True})

        if stale_share_ids:
            async with self.store.transaction():
                placeholders = ",".join("?" for _ in stale_share_ids)
                await self.store.db.execute(
                    f"UPDATE pending_shares SET status='dismissed' "
                    f"WHERE status='pending' AND id IN ({placeholders})",
                    tuple(stale_share_ids),
                )

        return promoted
