"""Durable jobs and reply outbox work queue backed by Store's SQLite journal."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .models import MAX_REPLY_WINDOW_SECONDS, Message
from .security import Rejected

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
    "ORDER BY created, rowid"
)
_CLAIMABLE_REPLY_FROM = (
    "FROM outbox o LEFT JOIN jobs j ON j.id=o.id "
    "WHERE o.status='pending' ORDER BY o.created, o.rowid"
)


class WorkQueueStore:
    """Inbound job admission, claiming, wakeup scheduling, and durable reply outbox."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self.paused_chat_platforms: Callable[[], set[str]] | None = None
        self._platform_revocations: dict[str, int] = {}

    def platform_epoch(self, platform: str) -> int:
        return self._platform_revocations.get(platform, 0)

    def check_reply_transport(self, reply: dict, platform: str) -> None:
        """Run locally before dispatch, including after slow media preparation."""
        if self.platform_epoch(platform) != reply.get("_platform_epoch", 0):
            raise Rejected("reply_invalidated")
        if self.paused_chat_platforms and platform in self.paused_chat_platforms():
            raise Rejected("plugin_not_dispatched")

    async def _candidate(self, now: float, *, reply: bool = False, probe: bool = False):
        """Skip only unstarted work awaiting a known chat transport's return."""
        store = self._store
        paused = self.paused_chat_platforms() if self.paused_chat_platforms else None
        if reply:
            if probe and not paused:
                return await store.one("SELECT 1 FROM outbox WHERE status='pending' LIMIT 1")
            columns = "o.*,j.created AS job_at,j.expires AS job_expires"
            source = _CLAIMABLE_REPLY_FROM
            params = ()
        else:
            columns = "j.*"
            source = f"FROM jobs j {_CLAIMABLE_JOB_WHERE}"
            params = (now, now)
        if not paused:
            return await store.one(f"SELECT {'1' if probe else columns} {source} LIMIT 1", params)
        # Platform is sealed inside the payload. Keep the usual SQL fast path
        # above and only walk past blocked rows during an actual outage.
        async with store.db.execute(f"SELECT {columns} {source}", params) as cursor:
            async for row in cursor:
                if row["expires"] < now or (not reply and row["kind"] != "message"):
                    return row
                payload = store.vault.open(row["id"], row["payload"])
                message = payload["message"] if reply else payload
                if message["platform"] not in paused:
                    return row
        return None

    def _reply_window(
        self,
        message_at: float,
        job_at: float | None,
        job_expires: float | None,
        *,
        video_extended: bool = False,
    ) -> tuple[float, bool]:
        """Return the strictest ordinary deadline or the validated video extension."""
        ttl = self._store.s.event_ttl_seconds
        if job_at is None or job_expires is None:
            return message_at + ttl, False
        start = min(message_at, job_at)
        video_limit = start + MAX_REPLY_WINDOW_SECONDS
        # Prefer explicit video_extended marker; keep tolerance fallback for legacy rows.
        if video_extended or (
            abs(job_expires - video_limit) <= 1e-3
            or abs(job_expires - (message_at + MAX_REPLY_WINDOW_SECONDS)) <= 1e-3
        ):
            return video_limit, True
        return min(job_expires, start + ttl), False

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
        # Re-scope pending messages and honor a shorter TTL before paid work can start.
        # Only an already validated video outbox can carry an extended deadline across restarts.
        for job in await store.all(
            "SELECT id,payload,created FROM jobs WHERE kind='message' AND status='pending'"
        ):
            message = Message.model_validate(store.vault.open(job["id"], job["payload"]))
            deadline = min(job["created"], message.created_at) + store.s.event_ttl_seconds
            await store.db.execute(
                "UPDATE jobs SET scope=?,expires=MIN(expires,?) WHERE id=?",
                (store.session_scope(message), deadline, job["id"]),
            )
        # A previous version could persist a longer ordinary outbox than its job.
        # Shorten it before it can block a newer turn in the same session.
        for row in await store.all(
            "SELECT o.id,o.payload,o.expires,j.created AS job_at,j.expires AS job_expires "
            "FROM outbox o JOIN jobs j ON j.id=o.id "
            "WHERE o.status='pending' AND j.kind='message' AND o.expires>=?",
            (time.time(),),
        ):
            payload = store.vault.open(row["id"], row["payload"])
            if payload["proactive"]:
                continue
            deadline, _ = self._reply_window(
                payload["message"]["created_at"],
                row["job_at"],
                row["job_expires"],
                video_extended=bool(payload.get("video_extended")),
            )
            if deadline < row["expires"]:
                await store.db.execute(
                    "UPDATE outbox SET expires=? WHERE id=?", (deadline, row["id"])
                )

    async def admit(self, message: Message, *, continuation_only: bool = False) -> str:
        store = self._store
        now = time.time()
        scope, subject = store.session_scope(message), store.subject(message)
        job_id = store.event_key(message)
        async with store.transaction():
            if await store.one("SELECT 1 FROM jobs WHERE id=?", (job_id,)):
                return "duplicate"
            continuation = None
            if continuation_only:
                continuation = await store.groups.continuation_in_transaction(message, now)
                if continuation is None:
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
            await store.groups.register_in_transaction(
                message, job_id, now, continuation=continuation
            )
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
            if not has_expired and not await self._candidate(now, probe=True):
                return None
        async with store.transaction():
            now = time.time()
            await store.db.execute(
                "UPDATE jobs SET status='expired',payload=NULL "
                "WHERE status='pending' AND expires<?",
                (now,),
            )
            row = await self._candidate(now)
            if not row:
                return None
            job = await store.groups.claim_in_transaction(row)
            if job and job["kind"] == "message":
                job["_platform_epoch"] = self.platform_epoch(job["payload"]["platform"])
            return job

    async def defer_unstarted_message(self, job: dict) -> None:
        """Undo a claim made just before disconnection. Keep the closed batch and its order."""
        store = self._store
        async with store.transaction():
            if self.platform_epoch(job["payload"]["platform"]) != job["_platform_epoch"]:
                return
            await store.db.execute(
                "UPDATE jobs SET status='pending',expires=CASE WHEN id=? THEN ? ELSE expires END "
                "WHERE kind='message' AND status='working' AND payload IS NOT NULL AND "
                "(id=? OR id IN (SELECT job_id FROM group_debounce_items WHERE batch_id="
                "(SELECT batch_id FROM group_debounce_items WHERE job_id=?)))",
                (job["id"], job.get("_leader_expires", job["expires"]), job["id"], job["id"]),
            )
        store.job_wakeup.set()

    async def finish(self, job_id: str, status: str = "done") -> None:
        store = self._store
        async with store.transaction():
            await store.groups.finish_in_transaction(job_id, status)
            await store.db.execute(
                "UPDATE jobs SET status=?,payload=NULL WHERE id=? AND status!='cancelled'",
                (status, job_id),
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
        if batch and batch.job["id"] == job_id:
            sources = batch.job.get("_reply_sources", {})
            if any(sources.values()):
                payload["reply_sources"] = sources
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
            if batch and batch.job["id"] == job_id and batch.cancel.is_set():
                raise asyncio.CancelledError
            if not proactive:
                job = await store.one(
                    "SELECT created,expires,status FROM jobs WHERE id=?", (job_id,)
                )
                if job and job["status"] == "cancelled":
                    return
                if job:
                    expires, is_video = self._reply_window(
                        message.created_at, job["created"], job["expires"]
                    )
                    if is_video:
                        payload["video_extended"] = True
                else:
                    # Synthetic replies (e.g. action feedback) need a matching 'done'
                    # jobs row so recall, /clear, serialization and recovery cover them.
                    await store.db.execute(
                        "INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,NULL,'done',?,?)",
                        (
                            job_id,
                            store.session_scope(message),
                            store.subject(message),
                            "message",
                            now,
                            expires,
                        ),
                    )
            await store.db.execute(
                "INSERT OR IGNORE INTO outbox VALUES (?,?,'pending',?,?)",
                (job_id, store.vault.seal(job_id, payload), now, expires),
            )
        store.reply_wakeup.set()

    async def cancel_platform_work(self, platforms: Any) -> None:
        store = self._store
        cancelled_any = False
        async with store.transaction():
            # 'sending' may already be on the wire. Leave it to the sender to
            # record its actual receipt, but invalidate any unsubmitted retry.
            for platform in platforms:
                self._platform_revocations[platform] = self.platform_epoch(platform) + 1
            for batch in store.groups.active.values():
                if batch.members and batch.members[0].platform in platforms:
                    batch.reason = "revoked"
                    batch.cancel.set()
            for table, predicate in (
                ("jobs", "kind='message' AND status IN ('pending','working')"),
                ("outbox", "status='pending'"),
            ):
                pending = await store.all(f"SELECT id,payload FROM {table} WHERE {predicate}")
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
            if not await self._candidate(time.time(), reply=True, probe=True):
                return None
        async with store.transaction():
            now = time.time()
            await store.db.execute(
                "UPDATE outbox SET status='expired',payload=NULL "
                "WHERE status='pending' AND expires<?",
                (now,),
            )
            row = await self._candidate(now, reply=True)
            if not row:
                return None
            await store.db.execute("UPDATE outbox SET status='sending' WHERE id=?", (row["id"],))
            payload = store.vault.open(row["id"], row["payload"])
            # A restored ordinary outbox can outlive a newly shortened chat TTL.
            # Only the server's video job extension may override that current TTL.
            deadline, extended = self._reply_window(
                payload["message"]["created_at"], row["job_at"], row["job_expires"]
            )
            video_deadline = (
                min(row["expires"], deadline) if extended and not payload["proactive"] else None
            )
            return {
                **payload,
                "id": row["id"],
                "_platform_epoch": self.platform_epoch(payload["message"]["platform"]),
                "expires": row["expires"],
                "video_deadline": video_deadline,
            }

    async def defer_unsubmitted_reply(self, reply: dict) -> bool:
        """Preserve the original deadline and any earned sticker slot for a safe retry."""
        store = self._store
        reply_id = reply["id"]
        async with store.transaction():
            if self.platform_epoch(reply["message"]["platform"]) != reply.get("_platform_epoch", 0):
                return False
            sealed = None
            if reply.get("_meme_reserved"):
                row = await store.one("SELECT payload FROM outbox WHERE id=?", (reply_id,))
                if not row or not row["payload"]:
                    return False
                payload = store.vault.open(reply_id, row["payload"])
                payload["_meme_reserved"] = True
                sealed = store.vault.seal(reply_id, payload)
            cursor = await store.db.execute(
                "UPDATE outbox SET status='pending',payload=COALESCE(?,payload) "
                "WHERE id=? AND status='sending' "
                "AND payload IS NOT NULL AND NOT EXISTS "
                "(SELECT 1 FROM outbox_bubble_receipts WHERE reply_id=?)",
                (sealed, reply_id, reply_id),
            )
            return cursor.rowcount == 1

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
        hot = getattr(store.runtime, "hot_ring", None)
        if hot is not None:
            hot.revoke_turns(message)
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
