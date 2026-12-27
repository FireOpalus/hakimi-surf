"""Durable per-session debounce and a bounded, encrypted nearby-group window."""

import asyncio
import json
import re
import time
from dataclasses import dataclass, field

from .attention import WAKE_WORDS
from .bot_server import escape_data, is_persona_owner
from .context_budget import estimate_tokens
from .debounce_policy import DebounceConfig
from .gemini_wire import decision_batch_overhead
from .models import Message
from .security import Rejected, authorize

SCHEMA = """
CREATE TABLE IF NOT EXISTS message_recalls (event TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS local_quick_acks (scope TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS outbox_bubble_receipts (
 reply_id TEXT NOT NULL, position INTEGER NOT NULL, payload BLOB NOT NULL,
 created REAL NOT NULL, applied INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(reply_id,position));
CREATE TABLE IF NOT EXISTS group_debounce_batches (
 id TEXT PRIMARY KEY, scope TEXT NOT NULL, first_at REAL NOT NULL,
 ready_at REAL NOT NULL, closed INTEGER NOT NULL DEFAULT 0,
 count INTEGER NOT NULL, chars INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS group_debounce_scope ON group_debounce_batches(scope,closed,ready_at);
CREATE TABLE IF NOT EXISTS group_debounce_items (
 job_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS group_debounce_items_batch ON group_debounce_items(batch_id);
CREATE TABLE IF NOT EXISTS group_recent_messages (
 event TEXT PRIMARY KEY, scope TEXT NOT NULL, at REAL NOT NULL,
 event_at REAL NOT NULL, payload BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS group_recent_scope ON group_recent_messages(scope,at);
CREATE INDEX IF NOT EXISTS group_recent_at ON group_recent_messages(at);
CREATE TABLE IF NOT EXISTS group_consumed_images (
 scope TEXT NOT NULL, event_id TEXT NOT NULL, at REAL NOT NULL,
 PRIMARY KEY(scope,event_id)
);
CREATE INDEX IF NOT EXISTS group_consumed_scope ON group_consumed_images(scope,at);
CREATE TABLE IF NOT EXISTS group_consumed_files (
 scope TEXT NOT NULL, event_id TEXT NOT NULL, at REAL NOT NULL,
 PRIMARY KEY(scope,event_id)
);
CREATE INDEX IF NOT EXISTS group_consumed_files_scope ON group_consumed_files(scope,at);
CREATE TABLE IF NOT EXISTS group_consumed_audios (
 scope TEXT NOT NULL, event_id TEXT NOT NULL, at REAL NOT NULL,
 PRIMARY KEY(scope,event_id)
);
CREATE INDEX IF NOT EXISTS group_consumed_audios_scope ON group_consumed_audios(scope,at);
"""
MAX_BATCH_MESSAGES = 16
MAX_BATCH_CHARS = 24000
CONTEXT_TTL = 300
# A pending link's title and description can still be in flight. The gate sees
# at most two (120 + 160) character previews after sanitize_previews_for_prompt.
# Each escaped character costs at most three estimated tokens or six JSON bytes.
_PREVIEW_CHARS = 2 * (120 + 160)
_PREVIEW_TOKENS = 3 * _PREVIEW_CHARS + 64  # includes the JSON keys and delimiters
_PREVIEW_BYTES = 6 * _PREVIEW_CHARS + 512  # includes the empty gate frame
# Detection and requeue must agree. A withdrawn command could otherwise block
# the merge forever, or a withdrawn message could invalidate the entire batch.
_PENDING_FOLLOWUP = (
    "kind='message' AND status='pending' AND expires>? "
    "AND NOT EXISTS (SELECT 1 FROM message_recalls WHERE event=jobs.id) "
    "AND rowid>(SELECT rowid FROM jobs WHERE id=?)"
)


def other_mentions(message: Message | None) -> bool:
    """Genuine top-level mentions only; replying to a bot or sharing a link is not an exemption."""
    if message is None or message.platform != "onebot" or message.kind != "group":
        return False
    if not message.mentioned_ids or message.bot_id in message.mentioned_ids:
        return False
    direct = message.command_text if message.command_text is not None else message.text
    return not any(word in direct for word in WAKE_WORDS)


def direct_command(message):
    if any(a.origin in {"", "当前消息"} for a in getattr(message, "audios", ())):
        return False
    direct = message.command_text if message.command_text is not None else message.text
    return direct.lstrip().startswith("/")


def recall_targets(store, message, job_id=None):
    """Use the same conversation-scoped keys for queued work and delivery checks."""
    yield message.event_id, job_id or store.event_key(message)
    for ref in message.quoted_event_ids:
        yield ref, store.event_key(message.model_copy(update={"event_id": ref}))


def recall_queries(events):
    keys = list(dict.fromkeys(events))
    for offset in range(0, len(keys), 500):
        chunk = tuple(keys[offset : offset + 500])
        yield f"FROM message_recalls WHERE event IN ({','.join('?' for _ in chunk)})", chunk


def record_line(message):
    # Both nickname and text remain JSON data; only actual protocol ids establish authorship.
    return json.dumps(
        {
            "event_id": message.event_id,
            "sender_id": message.user_id,
            "sender_nickname": message.sender_nickname,
            "text": message.text,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


@dataclass
class ActiveBatch:
    job: dict
    members: list
    phase: str = "gate"
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    reason: str = ""
    sealed: bool = False


class GroupPipeline:
    def __init__(self, store, *, clock=None):
        self.store, self.s = store, store.s
        self.clock = clock or (lambda: time.time())
        self.active = {}
        self.query_options = None

    @property
    def config(self):
        return self.store.runtime.debounce_override or DebounceConfig.from_settings(self.s)

    def delay(self, message, config=None):
        config = config or self.config
        explicit = message.attention_reason in {"mention", "reply"} or message.kind == "private"
        raw = message.command_text if message.command_text is not None else message.text
        spoken = re.sub(
            r"\[(?:图片|商城贴纸|提及机器人|提及群友|附图|语音|文件(?:[:：][^\]]*)?)\]", "", raw
        ).strip()
        pure_image = bool(message.images or message.files) and not spoken
        incomplete = pure_image or (
            not (message.images or message.files)
            and bool(
                re.search(
                    r"(?:你看这个(?:报错|图|问题)?|看下这个|等下|等等|还有|比如|例如|看这里)"
                    r"[：:，,。 ]*$",
                    raw,
                )
            )
        )
        if incomplete:
            return (
                config.mention_incomplete_seconds
                if explicit
                else config.ordinary_incomplete_seconds
            )
        return config.mention_debounce_seconds if explicit else config.group_debounce_seconds

    async def retime_pending_in_transaction(self, config):
        """Re-time only open, unclaimed work; never interrupt an in-flight reply."""
        now = self.clock()
        batches = await self.store.all(
            "SELECT * FROM group_debounce_batches WHERE closed=0 AND ready_at>?", (now,)
        )
        for batch in batches:
            rows = await self.store.all(
                "SELECT j.* FROM jobs j JOIN group_debounce_items i ON i.job_id=j.id "
                "WHERE i.batch_id=? ORDER BY j.created DESC,j.rowid DESC",
                (batch["id"],),
            )
            if not rows or any(row["status"] != "pending" for row in rows):
                continue
            latest = rows[0]
            message = Message.model_validate(self.store.vault.open(latest["id"], latest["payload"]))
            ready = min(
                latest["created"] + self.delay(message, config),
                batch["first_at"] + config.group_debounce_max_seconds,
            )
            if config.group_debounce_seconds <= 0:
                ready = now
            await self.store.db.execute(
                "UPDATE group_debounce_batches SET ready_at=? WHERE id=?", (ready, batch["id"])
            )
        if batches:
            wakeup = getattr(self.store, "job_wakeup", None)
            if wakeup is not None:
                wakeup.set()

    def begin(self, job):
        # A claimed job may still have been waiting for the dialogue lock
        # when the platform was disabled and its active batches cancelled.
        if "_platform_epoch" in job and job["_platform_epoch"] != self.store.queue.platform_epoch(
            job["payload"]["platform"]
        ):
            raise Rejected("reply_invalidated")
        members = [Message.model_validate(m) for m in job.get("batch_messages", [])]
        members = members or [Message.model_validate(job["payload"])]
        batch = ActiveBatch(job, members)
        self.active[job["scope"]] = batch
        return batch

    def phase(self, message, value):
        batch = self.active.get(self.store.session_scope(message))
        if batch:
            batch.phase = value

    async def withdrawn_events(self, keyed_messages):
        """Resolve messages and their quotes in one batch under the caller's store lock."""
        hot = getattr(self.store.runtime, "hot_ring", None)
        by_event = {}
        withdrawn = set()
        for key, msg in keyed_messages:
            for ref, event in recall_targets(self.store, msg, key):
                if hot is not None and hot.recalled(msg, ref):
                    withdrawn.add(key)
                by_event.setdefault(event, set()).add(key)
        for query, params in recall_queries(by_event):
            for event in await self.store.all(f"SELECT event {query}", params):
                withdrawn.update(by_event[event["event"]])
        return withdrawn

    async def _current_members(self, rows, *, discard=False):
        members = [
            (row, Message.model_validate(self.store.vault.open(row["id"], row["payload"])))
            for row in rows
        ]
        withdrawn = await self.withdrawn_events((row["id"], msg) for row, msg in members)
        if withdrawn and discard:
            await self.store.db.executemany(
                "UPDATE jobs SET status='cancelled',payload=NULL WHERE id=?",
                [(key,) for key in withdrawn],
            )
        return [(row, msg) for row, msg in members if row["id"] not in withdrawn]

    async def begin_video(self, message):
        """Catch follow-ups admitted during screening before starting a long watch."""
        scope = self.store.session_scope(message)
        batch = self.active.get(scope)
        if not batch:
            return
        # Enable live interrupts first. Both sides of the transition use the
        # same pending rows, recall checks and command boundaries.
        batch.phase = "generating"
        await self._interrupt_pending(scope, batch)
        if batch.cancel.is_set():
            raise asyncio.CancelledError

    async def interrupt(self, message):
        scope = self.store.session_scope(message)
        batch = self.active.get(scope)
        if batch and self._can_interrupt(batch, message):
            await self._interrupt_pending(scope, batch, event_id=message.event_id)

    @property
    def _batch_byte_limit(self):
        return min(MAX_BATCH_CHARS, self.s.max_context_bytes // 2)

    def _decision_text_limit(self, message):
        policy = (
            self.s.group_policies.get(f"{message.platform}:{message.conversation_id}", "at_only")
            if message.kind == "group"
            else None
        )
        queries = self.query_options(message=message) if self.query_options else {}
        ceiling = max(
            self.store.runtime.provider_routing.config.decision_context_tokens,
            self.s.decision_input_tokens,
        )
        return ceiling - decision_batch_overhead(message.kind, policy, tuple(queries.items()))

    @staticmethod
    def _escaped_record(message):
        # Each record is embedded as JSON inside the decision input's JSON string.
        # Its two outer quotes cover the escaped newline between records.
        return escape_data(json.dumps(record_line(message), ensure_ascii=False))

    def message_size(self, message):
        return len(self._escaped_record(message).encode()) + 2

    def _fitting_count(self, messages, tokens):
        """Check full records with the same framing as screening, without truncation."""
        limit = self._batch_byte_limit
        size = 0
        previews_reserved = False
        for index, msg in enumerate(messages):
            wire = self._escaped_record(msg)
            size += len(wire.encode()) + 2
            if not previews_reserved and (
                msg.card_urls or "http://" in msg.text or "https://" in msg.text
            ):
                tokens -= _PREVIEW_TOKENS
                limit = min(limit, self.s.max_context_bytes - _PREVIEW_BYTES)
                previews_reserved = True
            if size > limit:
                return index
            tokens -= estimate_tokens(wire)
            if tokens < 0:
                return index
        return len(messages)

    def _mergeable_followups(self, originals, pending):
        """Keep the working turn and only the consecutive follow-ups that fit beside it."""
        messages = list(originals)
        for _, msg in pending:
            if (
                len(messages) >= MAX_BATCH_MESSAGES
                or direct_command(msg)
                or self.store.bot_guard.known_bot(msg)
            ):
                break
            messages.append(msg)
        if len(messages) == len(originals):
            return []
        limit = self._decision_text_limit(messages[0])
        count = max(0, self._fitting_count(messages, limit) - len(originals))
        # Never detach an at_only continuation from the invitation that admitted it.
        if 0 < count < len(pending):
            excluded = {row["batch_id"] for row, _ in pending[count:] if row["batch_id"]}
            for index, (row, _) in enumerate(pending[:count]):
                if row["batch_id"] in excluded:
                    return pending[:index]
        return pending[:count]

    async def _interrupt_pending(self, scope, batch, *, event_id=None):
        async with self.store.lock:
            if self.active.get(scope) is not batch or batch.sealed or batch.cancel.is_set():
                return
            rows = await self.store.all(
                "SELECT id,payload,"
                "(SELECT batch_id FROM group_debounce_items WHERE job_id=jobs.id) "
                f"AS batch_id FROM jobs WHERE scope=? AND {_PENDING_FOLLOWUP} "
                "ORDER BY created,rowid LIMIT ?",
                (scope, self.clock(), batch.job["id"], MAX_BATCH_MESSAGES),
            )
            candidates = self._mergeable_followups(batch.members, await self._current_members(rows))
            for row, candidate in candidates:
                if event_id is not None and candidate.event_id != event_id:
                    continue
                if not self._can_interrupt(batch, candidate):
                    continue
                if not authorize(candidate, self.s):
                    # An unaddressed continuation depends on an invitation in
                    # its own batch, which may have been withdrawn since admit().
                    if not (
                        candidate.kind == "group"
                        and row["batch_id"]
                        and authorize(candidate.model_copy(update={"addressed": True}), self.s)
                        and any(
                            item["batch_id"] == row["batch_id"] and self._invites_reply(member)
                            for item, member in candidates
                        )
                    ):
                        continue
                batch.reason = "followup"
                batch.cancel.set()
                break

    def _invites_reply(self, message):
        return message.invites_group_review and authorize(message, self.s)

    def _can_interrupt(self, batch, message):
        return (
            batch.phase == "generating"
            and not batch.sealed
            and not batch.cancel.is_set()
            and not direct_command(message)
            and not self.store.bot_guard.known_bot(message)
            and message.user_id
            == next((m.user_id for m in batch.members if m.addressed), batch.members[0].user_id)
            and not any(
                m.event_id == message.event_id
                or direct_command(m)
                or self.store.bot_guard.known_bot(m)
                for m in batch.members
            )
        )

    def recall(self, message, event_id):
        batch = self.active.get(self.store.session_scope(message))
        if batch and any(event_id in {m.event_id, *m.quoted_event_ids} for m in batch.members):
            batch.reason = "recall"
            batch.cancel.set()

    async def state(self, message):
        scope = self.store.session_scope(message)
        if scope in self.active:
            return self.active[scope].phase
        async with self.store.lock:
            row = await self.store.one(
                "SELECT 1 FROM jobs WHERE scope=? AND status='pending' LIMIT 1", (scope,)
            )
        return "debouncing" if row else "idle"

    async def requeue_interrupted(self, job):
        # The batch may contain several originals with distinct deadlines. Once
        # the chat window closed, or a watch reached billable work, replaying
        # any of them can select the same video again. Keep the new request pending.
        chat_expires = job.get("_chat_expires")
        if job.get("_watch_started") or (chat_expires is not None and chat_expires <= self.clock()):
            await self.store.finish(job["id"], "superseded")
            return
        async with self.store.transaction():
            rows = await self.store.all(
                "SELECT id,payload,status,created,"
                "(SELECT batch_id FROM group_debounce_items WHERE job_id=jobs.id) "
                "AS batch_id FROM jobs WHERE scope=? "
                f"AND (status='working' OR ({_PENDING_FOLLOWUP})) ORDER BY created,rowid",
                (job["scope"], self.clock(), job["id"]),
            )
            current = await self._current_members(rows, discard=True)
            working = [(r, m) for r, m in current if r["status"] == "working"]
            if not working:
                return
            pending = [(r, m) for r, m in current if r["status"] == "pending"]
            selected = working + self._mergeable_followups([m for _, m in working], pending)
            # More input can arrive after cancellation. Leave overflow in its original
            # queue and release this batch first, as on a full batch at admission.
            closed = len(selected) < len(current) or len(selected) == MAX_BATCH_MESSAGES
            batch_id = working[0][0]["id"]
            now = self.clock()
            delay = (
                0
                if closed
                else min(self.delay(selected[-1][1]), self.config.group_debounce_max_seconds)
            )
            await self.store.db.execute(
                "INSERT OR REPLACE INTO group_debounce_batches VALUES (?,?,?,?,?,?,?)",
                (
                    batch_id,
                    job["scope"],
                    now,
                    now + delay,
                    closed,
                    len(selected),
                    sum(self.message_size(m) for _, m in selected),
                ),
            )
            for row, original in selected:
                # A video extension belongs to the interrupted turn, not its replacement.
                deadline = min(row["created"], original.created_at) + self.s.event_ttl_seconds
                if row["id"] == job["id"]:
                    deadline = min(deadline, job.get("_chat_expires", deadline))
                await self.store.db.execute(
                    "UPDATE jobs SET status='pending',expires=MIN(expires,?) WHERE id=?",
                    (deadline, row["id"]),
                )
                await self.store.db.execute(
                    "INSERT OR REPLACE INTO group_debounce_items VALUES (?,?)",
                    (row["id"], batch_id),
                )
        wakeup = getattr(self.store, "job_wakeup", None)
        if wakeup is not None:
            wakeup.set()

    async def initialize(self):
        async with self.store.transaction():
            for stmt in SCHEMA.split(";"):
                sql = stmt.strip()
                if sql:
                    await self.store.db.execute(sql)

    async def _open_members(self, batch, now):
        rows = await self.store.all(
            "SELECT j.id,j.payload FROM jobs j JOIN group_debounce_items i ON i.job_id=j.id "
            "WHERE i.batch_id=? AND j.status='pending' AND j.expires>?",
            (batch["id"], now),
        )
        return [msg for _, msg in await self._current_members(rows)]

    async def _fits_debounce(self, batch, message, size, now, *, members=None):
        total = batch["chars"] + size
        if batch["count"] >= MAX_BATCH_MESSAGES or total > self._batch_byte_limit:
            return False
        tokens = self._decision_text_limit(message)
        # Each escaped UTF-8 byte costs at most one estimated token. Short batches
        # can fit even with previews; avoid another query and decrypting any payloads.
        if total + _PREVIEW_TOKENS <= tokens and total + _PREVIEW_BYTES <= self.s.max_context_bytes:
            return True
        if members is None:
            members = await self._open_members(batch, now)
        records = [*members, message]
        return self._fitting_count(records, tokens) == len(records)

    async def continuation_in_transaction(self, message, now):
        """Return the specific batch that can admit this follow-up in this transaction."""
        if (
            message.kind != "group"
            or other_mentions(message)
            or direct_command(message)
            or self.store.bot_guard.known_bot(message)
            or not authorize(message.model_copy(update={"addressed": True}), self.s)
            or self.config.group_debounce_seconds <= 0
            or self.config.group_debounce_max_seconds <= 0
        ):
            return None
        batch = await self.store.one(
            "SELECT b.* FROM group_debounce_batches b WHERE scope=? AND closed=0 "
            "AND ready_at>? ORDER BY first_at DESC,rowid DESC LIMIT 1",
            (self.store.session_scope(message), now),
        )
        if not batch:
            return None
        members = await self._open_members(batch, now)
        # A historical smart_reply batch cannot turn into an at_only trigger after a
        # policy edit. The invitation must come from an actual admitted original.
        if not any(self._invites_reply(msg) for msg in members):
            return None
        size = self.message_size(message)
        if not await self._fits_debounce(batch, message, size, now, members=members):
            return None
        return batch, size

    async def can_continue(self, message):
        # Advisory only; Store.admit repeats this check atomically with job insertion.
        async with self.store.lock:
            return await self.continuation_in_transaction(message, self.clock()) is not None

    async def register_in_transaction(self, message, job_id, now, *, continuation=None):
        scope = self.store.session_scope(message)
        delay = self.delay(message)
        maximum = self.config.group_debounce_max_seconds
        standalone = direct_command(message) or self.store.bot_guard.known_bot(message)
        if standalone:
            # Older group work must become eligible before a subsequent reset/command.
            await self.store.db.execute(
                "UPDATE group_debounce_batches SET ready_at=MIN(ready_at,?),closed=1 "
                "WHERE scope=? AND closed=0",
                (now, scope),
            )
        if continuation is not None:
            # Admission already checked membership, withdrawals and capacity
            # under this same store lock. Never detach an unaddressed follow-up.
            batch, size = continuation
        else:
            if self.config.group_debounce_seconds <= 0 or delay <= 0 or maximum <= 0:
                return
            size = self.message_size(message)
            if size > self._batch_byte_limit:
                return  # Never truncate user content just to fit a batch.
            batch = None
            if not standalone:
                busy = bool(
                    await self.store.one(
                        "SELECT 1 FROM jobs WHERE scope=? AND status='working' LIMIT 1", (scope,)
                    )
                )
                batch = await self.store.one(
                    "SELECT b.* FROM group_debounce_batches b WHERE scope=? AND closed=0 "
                    "AND (ready_at>? OR ?=1) AND EXISTS "
                    "(SELECT 1 FROM group_debounce_items i JOIN jobs j "
                    "ON j.id=i.job_id WHERE i.batch_id=b.id AND j.status='pending') "
                    "ORDER BY first_at DESC,rowid DESC LIMIT 1",
                    (scope, now, int(busy)),
                )
            if batch and not await self._fits_debounce(batch, message, size, now):
                await self.store.db.execute(
                    "UPDATE group_debounce_batches SET closed=1,ready_at=MIN(ready_at,?) "
                    "WHERE id=?",
                    (now, batch["id"]),
                )
                batch = None
        if batch:
            batch_id = batch["id"]
            ready_at = min(now + delay, batch["first_at"] + maximum)
            await self.store.db.execute(
                "UPDATE group_debounce_batches SET ready_at=?,count=count+1,chars=chars+? "
                "WHERE id=?",
                (ready_at, size, batch_id),
            )
        else:
            batch_id = job_id
            await self.store.db.execute(
                "INSERT INTO group_debounce_batches VALUES (?,?,?,?,0,1,?)",
                (batch_id, scope, now, now + min(delay, maximum), size),
            )
        await self.store.db.execute(
            "INSERT INTO group_debounce_items VALUES (?,?)", (job_id, batch_id)
        )
        count = (batch["count"] + 1) if batch else 1
        if (
            standalone
            or delay <= 0
            or count >= MAX_BATCH_MESSAGES
            or now >= (batch["first_at"] + maximum if batch else now + maximum)
        ):
            await self.store.db.execute(
                "UPDATE group_debounce_batches SET closed=1,ready_at=MIN(ready_at,?) WHERE id=?",
                (now, batch_id),
            )

    async def claim_in_transaction(self, row):
        item = await self.store.one(
            "SELECT batch_id FROM group_debounce_items WHERE job_id=?", (row["id"],)
        )
        if not item:
            job = dict(row)
            job["payload"] = self.store.vault.open(row["id"], row["payload"])
            await self.store.db.execute("UPDATE jobs SET status='working' WHERE id=?", (row["id"],))
            return job
        batch_id = item["batch_id"]
        rows = await self.store.all(
            "SELECT j.* FROM jobs j JOIN group_debounce_items i ON i.job_id=j.id "
            "WHERE i.batch_id=? AND j.status='pending' ORDER BY j.created,j.rowid",
            (batch_id,),
        )
        # A quote can be withdrawn after a merge but before the next claim.
        # Rebuild the anchor and deadline from the survivors only.
        members = await self._current_members(rows, discard=True)
        if not members:
            self.store.job_wakeup.set()
            return None
        row, first = members[0]
        job = dict(row)
        job["payload"] = first.model_dump()
        messages = [m for _, m in members]
        job["_leader_expires"] = row["expires"]
        job["expires"] = min(r["expires"] for r, _ in members)
        # The outbox is keyed by the leading job, even if someone else in the
        # batch arrived with an earlier deadline (e.g. before a TTL change).
        await self.store.db.execute(
            "UPDATE jobs SET status='working',expires=CASE WHEN id=? THEN ? ELSE expires END "
            "WHERE id IN "
            "(SELECT job_id FROM group_debounce_items WHERE batch_id=?) AND status='pending'",
            (row["id"], job["expires"], batch_id),
        )
        await self.store.db.execute(
            "UPDATE group_debounce_batches SET closed=1 WHERE id=?", (batch_id,)
        )
        job["batch_messages"] = [m.model_dump() for m in messages]
        if len(messages) > 1:
            ordinary = [m for m in messages if not is_persona_owner(m, self.s)]
            anchor = (ordinary or messages)[-1]
            addressed = next(
                (m for m in messages if m.attention_reason == "mention"), None
            ) or next((m for m in messages if m.addressed), None)
            attention_reason = addressed.attention_reason if addressed else ""
            if not addressed and any(m.has_possible_alias for m in messages):
                attention_reason = "possible_alias"

            def unique(field, limit):
                items = []
                for m in messages:
                    for value in getattr(m, field):
                        if value not in items:
                            items.append(value)
                return items[:limit]

            merged = anchor.model_copy(
                update={
                    "text": "\n".join(record_line(m) for m in messages),
                    "command_text": "",  # No stitched input can become a privileged slash command.
                    "event_id": first.event_id,
                    "created_at": min(m.created_at for m in messages),
                    "addressed": bool(addressed),
                    "attention_reason": attention_reason,
                    "images": unique("images", 2),
                    "audios": unique("audios", 64),
                    "forward_ids": unique("forward_ids", 4),
                    "video_ids": unique("video_ids", 5),
                    "short_urls": unique("short_urls", 5),
                    "card_urls": unique("card_urls", 4),
                    "context_status": unique("context_status", 5),
                }
            )
            job["payload"] = merged.model_dump()
            job["subject"] = self.store.subject(merged)
        return job

    async def finish_in_transaction(self, job_id, status):
        await self.store.db.execute(
            "UPDATE jobs SET status=?,payload=NULL WHERE status='working' AND id IN "
            "(SELECT job_id FROM group_debounce_items WHERE batch_id="
            "(SELECT batch_id FROM group_debounce_items WHERE job_id=?))",
            (status, job_id),
        )

    async def observe(self, message):
        if message.kind != "group" or other_mentions(message):
            return
        if self.store.bot_guard.known_bot(message):
            if not self.store.bot_guard.may_observe_context(message):
                return
        elif not authorize(message.model_copy(update={"addressed": True}), self.s):
            return
        scope, event = self.store.session_scope(message), self.store.event_key(message)
        now = self.clock()
        async with self.store.transaction():
            await self.store.db.execute(
                "INSERT OR IGNORE INTO group_recent_messages VALUES (?,?,?,?,?)",
                (
                    event,
                    scope,
                    now,
                    message.created_at,
                    self.store.vault.seal("group-recent:" + event, message.model_dump()),
                ),
            )
            await self.store.db.execute(
                "DELETE FROM group_recent_messages WHERE at<?", (now - CONTEXT_TTL,)
            )
            await self.store.db.execute(
                "DELETE FROM group_recent_messages WHERE rowid IN "
                "(SELECT rowid FROM group_recent_messages WHERE scope=? "
                "ORDER BY at DESC,rowid DESC LIMIT -1 OFFSET 50)",
                (scope,),
            )
            await self.store.db.execute(
                "DELETE FROM group_recent_messages WHERE rowid IN "
                "(SELECT rowid FROM group_recent_messages "
                "ORDER BY at DESC,rowid DESC LIMIT -1 OFFSET 1000)"
            )

    async def previous_messages(self, message, batch_messages=None, *, limit=6):
        if message.kind != "group":
            return []
        originals = (
            [Message.model_validate(m) for m in batch_messages] if batch_messages else [message]
        )
        first = originals[0]
        scope, event = self.store.session_scope(first), self.store.event_key(first)
        async with self.store.lock:
            boundary = await self.store.one(
                "SELECT at,rowid FROM group_recent_messages WHERE event=? AND scope=?",
                (event, scope),
            )
            at, rowid = (
                (boundary[0], boundary[1]) if boundary else (self.clock(), 9223372036854775807)
            )
            rows = await self.store.all(
                "SELECT event,payload FROM group_recent_messages WHERE scope=? AND at>=? "
                "AND event_at<=? AND (at<? OR (at=? AND rowid<?)) "
                "ORDER BY at DESC,rowid DESC LIMIT ?",
                (
                    scope,
                    self.clock() - CONTEXT_TTL,
                    first.created_at,
                    at,
                    at,
                    rowid,
                    max(0, min(8, limit)),
                ),
            )
        return [
            Message.model_validate(
                self.store.vault.open("group-recent:" + r["event"], r["payload"])
            )
            for r in reversed(rows)
        ]

    async def _consumed_events(self, table: str, message) -> set[str]:
        if message.kind != "group":
            return set()
        scope = self.store.session_scope(message)
        async with self.store.lock:
            rows = await self.store.all(
                f"SELECT event_id FROM {table} WHERE scope=? AND at>=?",
                (scope, self.clock() - CONTEXT_TTL),
            )
        return {r[0] for r in rows}

    async def _mark_consumed(self, table: str, message, event_ids) -> None:
        clean = [str(eid) for eid in (event_ids or ()) if eid]
        if message.kind != "group" or not clean:
            return
        scope = self.store.session_scope(message)
        now = self.clock()
        async with self.store.transaction():
            for eid in dict.fromkeys(clean):
                await self.store.db.execute(
                    f"INSERT OR REPLACE INTO {table} VALUES (?,?,?)",
                    (scope, eid, now),
                )
            await self.store.db.execute(f"DELETE FROM {table} WHERE at<?", (now - CONTEXT_TTL,))

    async def consumed_image_events(self, message) -> set[str]:
        return await self._consumed_events("group_consumed_images", message)

    async def mark_images_consumed(self, message, event_ids) -> None:
        await self._mark_consumed("group_consumed_images", message, event_ids)

    async def consumed_file_events(self, message) -> set[str]:
        return await self._consumed_events("group_consumed_files", message)

    async def mark_files_consumed(self, message, event_ids) -> None:
        await self._mark_consumed("group_consumed_files", message, event_ids)

    async def consumed_audio_events(self, message) -> set[str]:
        return await self._consumed_events("group_consumed_audios", message)

    async def mark_audios_consumed(self, message, event_ids) -> None:
        await self._mark_consumed("group_consumed_audios", message, event_ids)

    async def clear_recent(self, message):
        scope = self.store.session_scope(message)
        async with self.store.transaction():
            await self.store.db.execute(
                "DELETE FROM group_recent_messages WHERE scope=?",
                (scope,),
            )
            await self.store.db.execute(
                "DELETE FROM group_consumed_images WHERE scope=?",
                (scope,),
            )
            await self.store.db.execute(
                "DELETE FROM group_consumed_files WHERE scope=?",
                (scope,),
            )
            await self.store.db.execute(
                "DELETE FROM group_consumed_audios WHERE scope=?",
                (scope,),
            )
            # A reset also discards accepted inputs that have not started processing.
            # Keep working jobs and their batch references for epoch checks and finish().
            await self.store.db.execute(
                "UPDATE jobs SET status='cancelled',payload=NULL "
                "WHERE kind='message' AND scope=? AND status='pending'",
                (scope,),
            )
            await self.store.db.execute(
                "UPDATE group_debounce_batches SET closed=1 WHERE scope=?",
                (scope,),
            )

    async def prune_in_transaction(self, now):
        await self.store.db.execute(
            "DELETE FROM group_recent_messages WHERE at<?", (now - CONTEXT_TTL,)
        )
        await self.store.db.execute(
            "DELETE FROM group_consumed_images WHERE at<?", (now - CONTEXT_TTL,)
        )
        await self.store.db.execute(
            "DELETE FROM group_consumed_files WHERE at<?", (now - CONTEXT_TTL,)
        )
        await self.store.db.execute(
            "DELETE FROM group_consumed_audios WHERE at<?", (now - CONTEXT_TTL,)
        )
        await self.store.db.execute(
            "DELETE FROM group_debounce_batches WHERE first_at<? AND NOT EXISTS "
            "(SELECT 1 FROM group_debounce_items i JOIN jobs j ON j.id=i.job_id "
            "WHERE i.batch_id=group_debounce_batches.id AND j.status IN ('pending','working'))",
            (now - 86400,),
        )
        await self.store.db.execute(
            "DELETE FROM group_debounce_items WHERE batch_id NOT IN "
            "(SELECT id FROM group_debounce_batches)"
        )
