"""Durable jobs and reply outbox work queue backed by Store's SQLite journal."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from .models import Message

if TYPE_CHECKING:
    from .store import Store

_CLAIMABLE_JOB_WHERE = (
    "WHERE status='pending' AND NOT EXISTS "
    "(SELECT 1 FROM jobs active WHERE active.scope=j.scope "
    "AND active.status='working') "
    "AND NOT EXISTS (SELECT 1 FROM outbox o JOIN jobs prev ON prev.id=o.id "
    "WHERE prev.scope=j.scope AND o.status IN ('pending','sending') AND o.expires>=?) "
    "AND NOT EXISTS (SELECT 1 FROM group_debounce_items i "
    "JOIN group_debounce_batches b ON b.id=i.batch_id "
    "WHERE i.job_id=j.id AND b.ready_at>?) "
    "ORDER BY created, rowid LIMIT 1"
)


class WorkQueueStore:
    """Inbound job admission, claiming, wakeup scheduling, and durable reply outbox."""

    def __init__(self, store: Store) -> None:
        self._store = store

    async def recover_on_open_in_transaction(self) -> None:
        """Mark interrupted in-flight work uncertain/abandoned and re-scope pending messages."""
        store = self._store
        # A crash may have occurred after charging/sending. Never blindly repeat it.
        await store.db.execute(
            "UPDATE jobs SET status='abandoned',payload=NULL WHERE status='working'"
        )
        await store.db.execute(
            "UPDATE outbox SET status='uncertain',payload=NULL WHERE status='sending'"
        )
        # Serialize all members of a group against the new shared conversation session.
        for job in await store.all(
            "SELECT id,payload FROM jobs WHERE kind='message' AND status='pending'"
        ):
            message = Message.model_validate(store.vault.open(job["id"], job["payload"]))
            await store.db.execute(
                "UPDATE jobs SET scope=? WHERE id=?", (store.session_scope(message), job["id"])
            )

    async def admit(self, message: Message, *, continuation_only: bool = False) -> str:
        store = self._store
        now = time.time()
        scope, subject = store.session_scope(message), store.subject(message)
        job_id = store.event_key(message)
        async with store.transaction():
            if await store.one("SELECT 1 FROM jobs WHERE id=?", (job_id,)):
                return "duplicate"
            if continuation_only and not await store.groups.continuation_in_transaction(
                message, now
            ):
                return "ignored"
            if store.bot_guard.known_bot(message) and store.bot_guard.hard_blocked(message):
                if await store.bot_guard.available_in_transaction(message, now) is None:
                    return "ignored"
            n = await store.one("SELECT COUNT(*) FROM jobs WHERE status IN ('pending','working')")
            if n[0] >= store.s.queue_capacity:
                return "full"
            bucket = int(now // 60)
            keys = [
                (f"user:{subject}:{bucket}", store.s.user_requests_per_minute),
                (f"global:{bucket}", store.s.global_requests_per_minute),
            ]
            for key, limit in keys:
                row = await store.one("SELECT n FROM counters WHERE key=?", (key,))
                if row and row[0] >= limit:
                    return "limited"
            # Grant consumption, rate counters and job insertion commit together.
            if not await store.bot_guard.consume_in_transaction(message, job_id, now):
                return "ignored"
            for key, _ in keys:
                await store.db.execute(
                    "INSERT INTO counters VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET n=n+1",
                    (key, now + 120),
                )
            await store.db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,'pending',?,?)",
                (
                    job_id,
                    scope,
                    subject,
                    "message",
                    store.vault.seal(job_id, message.model_dump()),
                    now,
                    min(
                        now + store.s.event_ttl_seconds,
                        message.created_at + store.s.event_ttl_seconds,
                    ),
                ),
            )
            await store.groups.register_in_transaction(message, job_id, now)
        store.job_wakeup.set()
        return "accepted"

    async def _next_job_delay(self, *, max_wait: float = 10.0) -> float:
        store = self._store
        now = time.time()
        async with store.lock:
            if not await store.one("SELECT 1 FROM jobs WHERE status='pending' LIMIT 1"):
                return max_wait
            deadlines: list[float] = []
            debounce_row = await store.one(
                "SELECT MIN(b.ready_at) FROM group_debounce_batches b "
                "JOIN group_debounce_items i ON i.batch_id=b.id "
                "JOIN jobs j ON j.id=i.job_id "
                "WHERE j.status='pending' AND b.ready_at>?",
                (now,),
            )
            if debounce_row and debounce_row[0] is not None:
                deadlines.append(float(debounce_row[0]))
            outbox_row = await store.one(
                "SELECT MIN(o.expires) FROM outbox o JOIN jobs prev ON prev.id=o.id "
                "WHERE o.status IN ('pending','sending') AND o.expires>=? "
                "AND EXISTS (SELECT 1 FROM jobs j WHERE j.scope=prev.scope AND j.status='pending')",
                (now,),
            )
            if outbox_row and outbox_row[0] is not None:
                deadlines.append(float(outbox_row[0]))
            exp_row = await store.one("SELECT MIN(expires) FROM jobs WHERE status='pending'")
            if exp_row and exp_row[0] is not None:
                deadlines.append(float(exp_row[0]))
        if not deadlines:
            return max_wait
        return min(max_wait, max(0.01, min(deadlines) - now))

    async def wait_for_job(self, *, max_wait: float = 10.0) -> None:
        wakeup = self._store.job_wakeup
        if wakeup.is_set():
            return
        delay = await self._next_job_delay(max_wait=max_wait)
        if wakeup.is_set():
            return
        try:
            await asyncio.wait_for(wakeup.wait(), timeout=delay)
        except TimeoutError:
            pass

    async def wait_for_reply(self, *, max_wait: float = 10.0) -> None:
        wakeup = self._store.reply_wakeup
        if wakeup.is_set():
            return
        try:
            await asyncio.wait_for(wakeup.wait(), timeout=max_wait)
        except TimeoutError:
            pass

    async def claim(self) -> dict[str, Any] | None:
        store = self._store
        now = time.time()
        async with store.lock:
            if not await store.one("SELECT 1 FROM jobs WHERE status='pending' LIMIT 1"):
                return None
            has_expired = await store.one(
                "SELECT 1 FROM jobs WHERE status='pending' AND expires<? LIMIT 1",
                (now,),
            )
            if not has_expired:
                candidate = await store.one(
                    f"SELECT 1 FROM jobs j {_CLAIMABLE_JOB_WHERE}",
                    (now, now),
                )
                if not candidate:
                    return None
        async with store.transaction():
            now = time.time()
            await store.db.execute(
                "UPDATE jobs SET status='expired',payload=NULL "
                "WHERE status='pending' AND expires<?",
                (now,),
            )
            row = await store.one(
                f"SELECT * FROM jobs j {_CLAIMABLE_JOB_WHERE}",
                (now, now),
            )
            if not row:
                return None
            return await store.groups.claim_in_transaction(row)

    async def finish(self, job_id: str, status: str = "done") -> None:
        store = self._store
        async with store.transaction():
            await store.groups.finish_in_transaction(job_id, status)
            await store.db.execute(
                "UPDATE jobs SET status=?,payload=NULL WHERE id=?", (status, job_id)
            )
        store.job_wakeup.set()

    async def enqueue_reply(
        self,
        job_id: str,
        message: Message,
        text: str,
        proactive: bool = False,
        *,
        session_epoch: Any = None,
        meme_tag: Any = None,
        meme_eligible: bool = False,
        participants: Any = None,
        segments: Any = None,
        allowed_at_qqs: Any = (),
        actions: Any = None,
        external_search: bool = False,
        audit_id: Any = None,
        consumed_image_events: Any = (),
        consumed_file_events: Any = (),
    ) -> None:
        store = self._store
        batch = store.groups.active.get(store.session_scope(message))
        if batch and batch.job["id"] == job_id:
            if batch.cancel.is_set():
                raise asyncio.CancelledError
            batch.sealed = True  # No follow-up may cancel/requeue a committed outbox.
        now = time.time()
        payload: dict[str, Any] = {
            "message": message.model_dump(),
            "text": text,
            "proactive": proactive,
        }
        if audit_id:
            payload["audit_id"] = audit_id
        if external_search:
            payload["external_search"] = True
        if actions is not None:
            payload.update(actions=actions, allowed_at_qqs=sorted(set(allowed_at_qqs)))
        if meme_eligible:
            payload.update(meme_tag=meme_tag, meme_eligible=True)
        if session_epoch is not None:
            payload["session_epoch"] = session_epoch
        if participants:
            payload["participants"] = [m.model_dump() for m in participants]
        if segments:
            payload["segments"] = segments
            payload["allowed_at_qqs"] = sorted(set(allowed_at_qqs))
        if consumed_image_events:
            payload["consumed_image_events"] = list(dict.fromkeys(consumed_image_events))
        if consumed_file_events:
            payload["consumed_file_events"] = list(dict.fromkeys(consumed_file_events))
        expires = now + 3600 if proactive else message.created_at + store.s.event_ttl_seconds
        async with store.transaction():
            if not proactive:
                job = await store.one("SELECT expires FROM jobs WHERE id=?", (job_id,))
                if job:
                    # Video jobs alone can extend their server-owned deadline, bounded to 15m.
                    expires = min(max(expires, job["expires"]), message.created_at + 900)
            await store.db.execute(
                "INSERT OR IGNORE INTO outbox VALUES (?,?,'pending',?,?)",
                (job_id, store.vault.seal(job_id, payload), now, expires),
            )
        store.reply_wakeup.set()

    async def cancel_platform_work(self, platforms: Any) -> None:
        store = self._store
        cancelled_any = False
        async with store.transaction():
            for table, predicate in (("jobs", "kind='message' AND "), ("outbox", "")):
                pending = await store.all(
                    f"SELECT id,payload FROM {table} WHERE {predicate}status='pending'"
                )
                ids = []
                for row in pending:
                    payload = store.vault.open(row["id"], row["payload"])
                    message = payload["message"] if table == "outbox" else payload
                    if message["platform"] in platforms:
                        ids.append((row["id"],))
                if ids:
                    cancelled_any = True
                    await store.db.executemany(
                        f"UPDATE {table} SET status='cancelled',payload=NULL WHERE id=?", ids
                    )
        if cancelled_any:
            store.job_wakeup.set()

    async def claim_reply(self) -> dict | None:
        store = self._store
        async with store.lock:
            if not await store.one("SELECT 1 FROM outbox WHERE status='pending' LIMIT 1"):
                return None
        async with store.transaction():
            await store.db.execute(
                "UPDATE outbox SET status='expired',payload=NULL "
                "WHERE status='pending' AND expires<?",
                (time.time(),),
            )
            row = await store.one(
                "SELECT * FROM outbox WHERE status='pending' ORDER BY created LIMIT 1"
            )
            if not row:
                return None
            await store.db.execute("UPDATE outbox SET status='sending' WHERE id=?", (row["id"],))
            return {"id": row["id"], **store.vault.open(row["id"], row["payload"])}

    async def finish_reply(self, reply_id: str, status: str) -> bool:
        store = self._store
        async with store.transaction():
            cursor = await store.db.execute(
                "UPDATE outbox SET status=?,payload=NULL WHERE id=? AND status='sending'",
                (status, reply_id),
            )
            updated = cursor.rowcount == 1
        if updated:
            store.job_wakeup.set()
        return updated

    async def cancel_session_replies(self, message: Message) -> None:
        # Jobs already carry a HMAC session scope. Never decrypt other sessions' outboxes.
        store = self._store
        async with store.transaction():
            cursor = await store.db.execute(
                "UPDATE outbox SET status='cancelled',payload=NULL "
                "WHERE status IN ('pending','sending') AND id IN "
                "(SELECT id FROM jobs WHERE kind='message' AND scope=?)",
                (store.session_scope(message),),
            )
            changed = cursor.rowcount > 0
        if changed:
            store.job_wakeup.set()
