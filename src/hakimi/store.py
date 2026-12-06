import asyncio
import fcntl
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
import anyio

from . import model_accounting
from .bot_guard import SCHEMA as BOT_SCHEMA
from .bot_guard import BotInteractionGuard
from .budget_calendar import SCHEMA as CALENDAR_SCHEMA
from .budget_calendar import initialize_calendar
from .budget_policy import BudgetConfig
from .config import Settings
from .group_pipeline import GroupPipeline
from .models import Message, Video
from .proactive_policy import SCHEMA as PROACTIVE_SCHEMA
from .public_memory import SCHEMA as PUBLIC_MEMORY_SCHEMA
from .runtime_state import SCHEMA as RUNTIME_SCHEMA
from .runtime_state import RuntimeState
from .security import Rejected, Vault
from .sqlite_ddl import exec_ddl_statements
from .store_budget import (
    VALID_PROVIDERS,
    BudgetLedgerStore,
    DigestReviewCredit,
    _classify_usage_category,
    _resolve_provider,
    microdollars,
)
from .store_queue import WorkQueueStore
from .usage_accounting import TokenUsage

__all__ = [
    "BudgetLedgerStore",
    "DigestReviewCredit",
    "SCHEMA",
    "Store",
    "VALID_PROVIDERS",
    "WorkQueueStore",
    "_classify_usage_category",
    "_resolve_provider",
    "microdollars",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, scope TEXT NOT NULL, subject TEXT NOT NULL, kind TEXT NOT NULL,
  payload BLOB, status TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(status, created);
CREATE INDEX IF NOT EXISTS jobs_scope_status ON jobs(scope, status);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created);
CREATE TABLE IF NOT EXISTS counters (
  key TEXT PRIMARY KEY, n INTEGER NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS consent (scope TEXT PRIMARY KEY, enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS memory (
  id INTEGER PRIMARY KEY, scope TEXT NOT NULL, payload BLOB NOT NULL, expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_scope ON memory(scope, id);
CREATE TABLE IF NOT EXISTS ledger (
  id TEXT PRIMARY KEY, day TEXT NOT NULL, subject TEXT NOT NULL, lane TEXT NOT NULL,
  amount INTEGER NOT NULL, reserved INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_day ON ledger(day, subject);
CREATE TABLE IF NOT EXISTS owner_digest_review_holds (
  id TEXT PRIMARY KEY, day TEXT NOT NULL, subject TEXT NOT NULL, amount INTEGER NOT NULL
);
CREATE VIEW IF NOT EXISTS budget_commitments AS
  SELECT day,subject,lane,amount FROM ledger UNION ALL
  SELECT day,subject,'proactive',amount FROM owner_digest_review_holds;
CREATE TABLE IF NOT EXISTS ledger_usage (
  id TEXT PRIMARY KEY, input_tokens INTEGER, output_tokens INTEGER,
  cached_tokens INTEGER, thought_tokens INTEGER, model_lane TEXT,
  estimated_amount INTEGER
);
CREATE TABLE IF NOT EXISTS ledger_work (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, work_id TEXT NOT NULL,
  root_kind TEXT NOT NULL, root_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_work_action ON ledger_work(kind, work_id);
CREATE INDEX IF NOT EXISTS ledger_work_root ON ledger_work(root_kind, root_id);
CREATE TABLE IF NOT EXISTS ledger_provider (
  id TEXT PRIMARY KEY, provider TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_usage_aggregates (
  period TEXT NOT NULL, provider TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0,
  charged_amount INTEGER NOT NULL DEFAULT 0, estimated_amount INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
  cached_tokens INTEGER NOT NULL DEFAULT 0, thought_tokens INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(period, provider)
);
CREATE TABLE IF NOT EXISTS usage_aggregates (
  period TEXT PRIMARY KEY, charged_amount INTEGER NOT NULL DEFAULT 0,
  calls INTEGER NOT NULL DEFAULT 0, known_usage_calls INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
  cached_tokens INTEGER NOT NULL DEFAULT 0, thought_tokens INTEGER NOT NULL DEFAULT 0,
  interaction_calls INTEGER NOT NULL DEFAULT 0, interaction_input_tokens INTEGER NOT NULL DEFAULT 0,
  cache_known_calls INTEGER NOT NULL DEFAULT 0, cache_known_input_tokens INTEGER NOT NULL DEFAULT 0,
  thought_known_calls INTEGER NOT NULL DEFAULT 0,
  estimated_amount INTEGER NOT NULL DEFAULT 0, estimated_calls INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS outbox (
  id TEXT PRIMARY KEY, payload BLOB, status TEXT NOT NULL,
  created REAL NOT NULL, expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_status_created ON outbox(status, created);
CREATE INDEX IF NOT EXISTS outbox_status_expires ON outbox(status, expires);
CREATE INDEX IF NOT EXISTS outbox_created ON outbox(created);
CREATE TABLE IF NOT EXISTS subscriptions (
  id TEXT PRIMARY KEY, subject TEXT NOT NULL, mid TEXT NOT NULL, target BLOB NOT NULL,
  initialized INTEGER NOT NULL DEFAULT 0, next_poll REAL NOT NULL DEFAULT 0,
  UNIQUE(subject, mid)
);
CREATE TABLE IF NOT EXISTS seen (
  subscription TEXT NOT NULL, bvid TEXT NOT NULL, created REAL NOT NULL,
  PRIMARY KEY(subscription, bvid)
);
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY, subject TEXT NOT NULL, payload BLOB NOT NULL, created REAL NOT NULL,
  public INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS group_policies (
  scope TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('at_only','smart_reply','muted'))
);
"""


class Store:
    """Single-host SQLite journal. One service process, multiple async consumers.

    One connection plus a transaction lock prevents coroutine transaction interleaving.
    flock deliberately rejects a second process before crash recovery is performed.
    Budget/cost accounting delegates to ``self.budget`` (``BudgetLedgerStore``) and
    jobs/outbox queueing delegates to ``self.queue`` (``WorkQueueStore``).
    """

    def __init__(self, settings: Settings):
        self.s = settings
        self.vault = Vault(settings.encryption_key.get_secret_value())
        self.lock = asyncio.Lock()
        self.db: aiosqlite.Connection
        self._process_lock = None
        self.bot_guard = BotInteractionGuard(self, settings)
        self.runtime = RuntimeState(self)
        self.groups = GroupPipeline(self)
        self.env_budget = BudgetConfig.from_settings(settings)
        self.budget_overridden = False
        self.budget_zone = ZoneInfo(settings.bot_timezone)
        self.job_wakeup = asyncio.Event()
        self.reply_wakeup = asyncio.Event()
        self.budget = BudgetLedgerStore(self)
        self.queue = WorkQueueStore(self)

    def _utc_now(self) -> datetime:
        return datetime.now(UTC)

    def local_now(self) -> datetime:
        return datetime.now(UTC).astimezone(self.budget_zone)

    async def open(self) -> None:
        self.s.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._process_lock = (self.s.data_dir / "service.lock").open("a+")
        try:
            fcntl.flock(self._process_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._process_lock.close()
            self._process_lock = None
            raise RuntimeError("Run exactly one service process per data directory") from None
        self.db = await aiosqlite.connect(self.s.data_dir / "hakimi.sqlite3", isolation_level=None)
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA journal_mode=WAL")
        await self.db.execute("PRAGMA synchronous=FULL")
        await self.db.execute("PRAGMA secure_delete=ON")
        await self.db.execute("PRAGMA busy_timeout=5000")
        async with self.transaction():
            await exec_ddl_statements(
                self.db,
                SCHEMA
                + BOT_SCHEMA
                + RUNTIME_SCHEMA
                + PROACTIVE_SCHEMA
                + PUBLIC_MEMORY_SCHEMA
                + CALENDAR_SCHEMA,
            )
        (self.s.data_dir / "hakimi.sqlite3").chmod(0o600)
        async with self.transaction():
            await self.db.execute(
                "INSERT OR IGNORE INTO budget_totals SELECT 1,COALESCE(SUM(amount),0) FROM ledger"
            )
            if "diagnostics" not in {
                r["name"] for r in await self.all("PRAGMA table_info(audit_events)")
            }:
                await self.db.execute("ALTER TABLE audit_events ADD COLUMN diagnostics TEXT")
            if "public" not in {r["name"] for r in await self.all("PRAGMA table_info(reports)")}:
                await self.db.execute(
                    "ALTER TABLE reports ADD COLUMN public INTEGER NOT NULL DEFAULT 0"
                )
            await self._initialize_usage_aggregates()
            await initialize_calendar(self)
            row = await self.one("SELECT value FROM meta WHERE key='key_check'")
            if row:
                self.vault.open("key_check", row[0])
            else:
                await self.db.execute(
                    "INSERT INTO meta VALUES ('key_check', ?)",
                    (self.vault.seal("key_check", "ok"),),
                )
            namespace = await self.one("SELECT value FROM meta WHERE key='namespace'")
            if namespace and self.vault.open("namespace", namespace[0]) != self.s.namespace:
                raise RuntimeError("A namespace change requires a separate data directory")
            await self.db.execute(
                "INSERT OR IGNORE INTO meta VALUES ('namespace',?)",
                (self.vault.seal("namespace", self.s.namespace),),
            )
            # Only unsubmitted output checks have holds. An actual review atomically
            # converts its hold to a normal reservation and follows normal crash accounting.
            for hold in await self.all("SELECT * FROM owner_digest_review_holds"):
                await self._release_digest_review_tx(hold)
            await self.queue.recover_on_open_in_transaction()
            for group, mode in self.s.group_policies.items():
                await self.db.execute(
                    "INSERT INTO group_policies VALUES (?,?) ON CONFLICT(scope) "
                    "DO UPDATE SET mode=excluded.mode",
                    (self.policy_key(group), mode),
                )
            for platform, groups in (
                ("onebot", self.s.onebot_allowed_groups),
                ("qq", self.s.qq_allowed_groups),
            ):
                for group in groups:
                    name = f"{platform}:{group}"
                    row = await self.one(
                        "SELECT mode FROM group_policies WHERE scope=?", (self.policy_key(name),)
                    )
                    if row:
                        self.s.group_policies[name] = row[0]
        await model_accounting.initialize(self)
        await self._reconcile_bill_aligned_v1()
        await model_accounting.initialize_thinking(self)
        await self.runtime.load_config()
        await self._load_budget_config()
        await self.groups.initialize()
        # Only new, explicitly attributed reservations can be recovered by model.
        # Historical unattributed ledger rows and their amounts remain untouched.
        pending = await self.all(
            "SELECT l.id FROM ledger l JOIN ledger_attribution a ON a.id=l.id "
            "WHERE l.status='reserved'"
        )
        for row in pending:
            await self.settle(row[0], None)
        await self._reconcile_search_unbilled_v1()

    async def close(self) -> None:
        if hasattr(self, "db"):
            await self.db.close()
        if self._process_lock is not None:
            self._process_lock.close()
            self._process_lock = None

    @asynccontextmanager
    async def transaction(self):
        async with self.lock:
            try:
                # SQLite may execute BEGIN even if awaiting its result is cancelled.
                await self.db.execute("BEGIN IMMEDIATE")
                yield
                await self.db.commit()
            except BaseException:
                # Keep the lock until cleanup survives AnyIO's repeated cancellation.
                with anyio.CancelScope(shield=True):
                    await self.db.rollback()
                raise

    async def one(self, sql: str, args: tuple = ()) -> aiosqlite.Row | None:
        async with self.db.execute(sql, args) as cur:
            return await cur.fetchone()

    async def all(self, sql: str, args: tuple = ()) -> list[aiosqlite.Row]:
        async with self.db.execute(sql, args) as cur:
            return await cur.fetchall()

    def scope(self, message: Message) -> str:
        return self.vault.digest("scope", *message.scope_parts(self.s.namespace))

    def subject(self, message: Message) -> str:
        return self.vault.digest("subject", *message.subject_parts(self.s.namespace))

    def session_scope(self, message: Message) -> str:
        return self.vault.digest("session-v2", *message.session_parts(self.s.namespace))

    def policy_key(self, group: str) -> str:
        platform = group.partition(":")[0]
        bot = self.s.onebot_self_id if platform == "onebot" else self.s.qq_app_id
        return self.vault.digest("policy", self.s.namespace, bot, group)

    def event_key(self, message: Message) -> str:
        return self.vault.digest(
            "event",
            self.s.namespace,
            message.platform,
            message.bot_id,
            message.kind,
            message.conversation_id,
            message.event_id,
        )

    # ── Budget & ledger facade (delegated to BudgetLedgerStore) ───────────────

    @staticmethod
    def _periods(day: str) -> tuple[str, str, str]:
        return BudgetLedgerStore._periods(day)

    async def _initialize_usage_aggregates(self) -> None:
        await self.budget._initialize_usage_aggregates()

    def _reconciled_unknown_microdollars(
        self, lane: str, model_lane: str | None, reserved: int
    ) -> int:
        return self.budget._reconciled_unknown_microdollars(lane, model_lane, reserved)

    async def _reconcile_bill_aligned_v1(self) -> None:
        await self.budget._reconcile_bill_aligned_v1()

    async def _reconcile_search_unbilled_v1(self) -> None:
        await self.budget._reconcile_search_unbilled_v1()

    async def _load_budget_config(self) -> None:
        await self.budget._load_budget_config()

    def _apply_budget(self, value: BudgetConfig) -> None:
        self.budget._apply_budget(value)

    async def budget_config_status(self) -> dict[str, Any]:
        return await self.budget.budget_config_status()

    async def set_budget_config(self, value: BudgetConfig | None) -> dict[str, Any]:
        return await self.budget.set_budget_config(value)

    async def _read_manual_balance_unlocked(self) -> dict | None:
        return await self.budget._read_manual_balance_unlocked()

    @staticmethod
    def _gcp_hard_stop_exhausted(gcp: Any, manual_set_micro: int | None) -> bool:
        return BudgetLedgerStore._gcp_hard_stop_exhausted(gcp, manual_set_micro)

    async def _account_balance_unlocked(self) -> dict:
        return await self.budget._account_balance_unlocked()

    async def account_balance_status(self) -> dict:
        return await self.budget.account_balance_status()

    async def set_account_balance(self, balance_usd: Decimal) -> dict:
        return await self.budget.set_account_balance(balance_usd)

    async def clear_account_balance(self) -> dict:
        return await self.budget.clear_account_balance()

    async def clear_budget_circuit(self) -> dict[str, Any]:
        return await self.budget.clear_budget_circuit()

    async def _charge_aggregates(self, day: str, delta: int, calls: int = 0) -> None:
        await self.budget._charge_aggregates(day, delta, calls)

    async def _calendar_carry(self, period: str) -> int:
        return await self.budget._calendar_carry(period)

    async def _paid_spend_since_unlocked(self, since_ts: float) -> int:
        return await self.budget._paid_spend_since_unlocked(since_ts)

    async def paid_spend_since(self, since_ts: float) -> int:
        return await self.budget.paid_spend_since(since_ts)

    async def _budget_refusal(self, day: str, subject: str, lane: str, amount: int) -> str:
        return await self.budget._budget_refusal(day, subject, lane, amount)

    async def can_reserve(self, subject: str, lane: str, usd: Decimal) -> bool:
        return await self.budget.can_reserve(subject, lane, usd)

    async def _release_digest_review_tx(self, hold: Any) -> None:
        await self.budget._release_digest_review_tx(hold)

    async def release_digest_review(self, credit: DigestReviewCredit) -> None:
        await self.budget.release_digest_review(credit)

    async def reserve(
        self,
        subject: str,
        lane: str,
        usd: Decimal,
        *,
        model_lane: str | None = None,
        thinking_level: str | None = None,
        provider: str | None = None,
        digest_review: DigestReviewCredit | None = None,
    ) -> str:
        return await self.budget.reserve(
            subject,
            lane,
            usd,
            model_lane=model_lane,
            thinking_level=thinking_level,
            provider=provider,
            digest_review=digest_review,
        )

    async def _accumulate_provider_usage(
        self,
        day: str,
        provider: str,
        amount: int,
        estimated: int | None,
        usage: TokenUsage | None,
    ) -> None:
        await self.budget._accumulate_provider_usage(day, provider, amount, estimated, usage)

    async def settle(
        self,
        reservation: str,
        actual: Decimal | None,
        *,
        usage: TokenUsage | None = None,
        discounted_actual: Decimal | None = None,
        fallback_actual: Decimal | None = None,
        model_lane: str | None = None,
        thinking_level: str | None = None,
        provider: str | None = None,
    ) -> None:
        await self.budget.settle(
            reservation,
            actual,
            usage=usage,
            discounted_actual=discounted_actual,
            fallback_actual=fallback_actual,
            model_lane=model_lane,
            thinking_level=thinking_level,
            provider=provider,
        )

    async def record_cache_usage(self, lane: str, usage: Any) -> None:
        await self.budget.record_cache_usage(lane, usage)

    async def _usage_categories(self, day: str) -> list[dict[str, Any]]:
        return await self.budget._usage_categories(day)

    async def usage_overview(self) -> dict:
        return await self.budget.usage_overview()

    async def usage(self) -> dict:
        return await self.budget.usage()

    async def budget_status(self) -> dict[str, Any]:
        return await self.budget.budget_status()

    async def lifetime_reconciliation_totals(
        self,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Return (lifetime_usage_row, vertex_paid_usage_row) for billing reconciliation."""
        return await self.budget.lifetime_reconciliation_totals()

    # ── Work queue & outbox facade (delegated to WorkQueueStore) ──────────────

    async def admit(self, message: Message, *, continuation_only: bool = False) -> str:
        return await self.queue.admit(message, continuation_only=continuation_only)

    async def _next_job_delay(self, *, max_wait: float = 10.0) -> float:
        return await self.queue._next_job_delay(max_wait=max_wait)

    async def wait_for_job(self, *, max_wait: float = 10.0) -> None:
        await self.queue.wait_for_job(max_wait=max_wait)

    async def wait_for_reply(self, *, max_wait: float = 10.0) -> None:
        await self.queue.wait_for_reply(max_wait=max_wait)

    async def claim(self) -> dict[str, Any] | None:
        return await self.queue.claim()

    async def finish(self, job_id: str, status: str = "done") -> None:
        await self.queue.finish(job_id, status)

    async def enqueue_reply(
        self,
        job_id: str,
        message: Message,
        text: str,
        proactive: bool = False,
        *,
        session_epoch=None,
        meme_tag=None,
        meme_eligible=False,
        participants=None,
        segments=None,
        allowed_at_qqs=(),
        actions=None,
        external_search=False,
        audit_id=None,
        consumed_image_events=(),
        consumed_file_events=(),
    ) -> None:
        await self.queue.enqueue_reply(
            job_id,
            message,
            text,
            proactive,
            session_epoch=session_epoch,
            meme_tag=meme_tag,
            meme_eligible=meme_eligible,
            participants=participants,
            segments=segments,
            allowed_at_qqs=allowed_at_qqs,
            actions=actions,
            external_search=external_search,
            audit_id=audit_id,
            consumed_image_events=consumed_image_events,
            consumed_file_events=consumed_file_events,
        )

    async def cancel_platform_work(self, platforms) -> None:
        await self.queue.cancel_platform_work(platforms)

    async def claim_reply(self) -> dict | None:
        return await self.queue.claim_reply()

    async def finish_reply(self, reply_id: str, status: str) -> bool:
        return await self.queue.finish_reply(reply_id, status)

    async def cancel_session_replies(self, message: Message) -> None:
        await self.queue.cancel_session_replies(message)

    # ── Conversation memory & consent ─────────────────────────────────────────

    async def memory_enabled(self, scope: str) -> bool:
        async with self.lock:
            row = await self.one("SELECT enabled FROM consent WHERE scope=?", (scope,))
            return bool(row and row[0])

    async def set_memory(self, scope: str, enabled: bool) -> None:
        async with self.transaction():
            await self.db.execute(
                "INSERT INTO consent VALUES (?,?) ON CONFLICT(scope) "
                "DO UPDATE SET enabled=excluded.enabled",
                (scope, int(enabled)),
            )
            if not enabled:
                await self.db.execute("DELETE FROM memory WHERE scope=?", (scope,))

    async def history(self, scope: str) -> list[dict]:
        async with self.lock:
            rows = await self.all(
                "SELECT payload FROM memory WHERE scope=? AND expires>? ORDER BY id DESC LIMIT ?",
                (scope, time.time(), self.s.memory_turns),
            )
            return [self.vault.open(scope, row[0]) for row in reversed(rows)]

    async def remember(self, scope: str, user: str, assistant: str) -> None:
        async with self.transaction():
            consent = await self.one("SELECT enabled FROM consent WHERE scope=?", (scope,))
            if not consent or not consent[0]:
                return
            await self.db.execute(
                "INSERT INTO memory(scope,payload,expires) VALUES (?,?,?)",
                (
                    scope,
                    self.vault.seal(scope, {"user": user, "assistant": assistant}),
                    time.time() + self.s.memory_ttl_seconds,
                ),
            )
            await self.db.execute(
                "DELETE FROM memory WHERE scope=? AND id NOT IN "
                "(SELECT id FROM memory WHERE scope=? ORDER BY id DESC LIMIT ?)",
                (scope, scope, self.s.memory_turns),
            )

    # ── Patrol subscriptions & reports ────────────────────────────────────────

    async def add_subscription(self, message: Message, mid: str) -> None:
        subject = self.subject(message)
        sub_id = self.vault.digest("subscription", subject, mid)
        # Keep only a delivery address, never a historical incoming message as a reply ticket.
        target = message.model_copy(update={"text": "", "event_id": "patrol"})
        async with self.transaction():
            if await self.one("SELECT 1 FROM subscriptions WHERE id=?", (sub_id,)):
                return
            count = (await self.one("SELECT COUNT(*) FROM subscriptions"))[0]
            if count >= self.s.max_subscriptions:
                raise Rejected("subscription_limit")
            await self.db.execute(
                "INSERT INTO subscriptions(id,subject,mid,target) VALUES (?,?,?,?)",
                (sub_id, subject, mid, self.vault.seal(sub_id, target.model_dump())),
            )

    async def subscriptions(self, subject: str | None = None) -> list[dict]:
        async with self.lock:
            sql = "SELECT * FROM subscriptions"
            rows = await self.all(
                sql + (" WHERE subject=?" if subject else ""), (subject,) if subject else ()
            )
            return [{**dict(r), "target": self.vault.open(r["id"], r["target"])} for r in rows]

    async def remove_subscription(self, subject: str, mid: str) -> None:
        sub_id = self.vault.digest("subscription", subject, mid)
        async with self.transaction():
            await self.db.execute("DELETE FROM subscriptions WHERE id=?", (sub_id,))
            await self.db.execute("DELETE FROM seen WHERE subscription=?", (sub_id,))
            await self.db.execute(
                "UPDATE jobs SET status='cancelled',payload=NULL "
                "WHERE scope=? AND status='pending'",
                (sub_id,),
            )

    async def poll_started(self, sub_id: str, next_poll: float) -> None:
        async with self.transaction():
            await self.db.execute(
                "UPDATE subscriptions SET next_poll=? WHERE id=?", (next_poll, sub_id)
            )

    async def ingest(self, sub_id: str, videos: list[Video]) -> int:
        now = time.time()
        async with self.transaction():
            sub = await self.one("SELECT * FROM subscriptions WHERE id=?", (sub_id,))
            if not sub:
                return 0
            known = {
                r[0]
                for r in await self.all("SELECT bvid FROM seen WHERE subscription=?", (sub_id,))
            }
            fresh = [v for v in videos if v.bvid not in known]
            if sub["initialized"]:
                fresh = sorted(fresh, key=lambda v: v.published_at)[: self.s.patrol_batch_size]
                count = (
                    await self.one(
                        "SELECT COUNT(*) FROM jobs WHERE status IN ('pending','working')"
                    )
                )[0]
                if not fresh or count >= self.s.queue_capacity:
                    return 0
                job_id = self.vault.digest("patrol", sub_id, [v.bvid for v in fresh])
                payload = {"subscription": sub_id, "videos": [v.model_dump() for v in fresh]}
                await self.db.execute(
                    "INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?,'pending',?,?)",
                    (
                        job_id,
                        sub_id,
                        sub["subject"],
                        "patrol",
                        self.vault.seal(job_id, payload),
                        now,
                        now + 86400,
                    ),
                )
            for video in fresh:
                await self.db.execute(
                    "INSERT OR IGNORE INTO seen VALUES (?,?,?)", (sub_id, video.bvid, now)
                )
            await self.db.execute("UPDATE subscriptions SET initialized=1 WHERE id=?", (sub_id,))
            ingested = len(fresh) if sub["initialized"] else 0
        if ingested:
            self.job_wakeup.set()
        return ingested

    async def save_report(self, subject: str, text: str, *, public: bool = False) -> None:
        async with self.transaction():
            await self.db.execute(
                "INSERT INTO reports(subject,payload,created,public) VALUES (?,?,?,?)",
                (subject, self.vault.seal(subject, text), time.time(), int(public)),
            )
            await self.db.execute(
                "DELETE FROM reports WHERE subject=? AND id NOT IN "
                "(SELECT id FROM reports WHERE subject=? ORDER BY id DESC LIMIT 10)",
                (subject, subject),
            )

    async def latest_reports(self, subject: str) -> list[str]:
        async with self.lock:
            rows = await self.all(
                "SELECT payload FROM reports WHERE subject=? AND created>? "
                "ORDER BY id DESC LIMIT 3",
                (subject, time.time() - 604800),
            )
            return [self.vault.open(subject, row[0]) for row in rows]

    # ── Pruning, WAL maintenance & admin/telemetry queries ────────────────────

    async def prune(self) -> None:
        now = time.time()
        async with self.transaction():
            await self.db.execute("DELETE FROM message_recalls WHERE at<?", (now - 86400,))
            await self.db.execute(
                "DELETE FROM outbox_bubble_receipts WHERE (applied=1 AND created<?) OR created<?",
                (now - 9 * 86400, now - 14 * 86400),
            )
            await self.db.execute("DELETE FROM local_quick_acks WHERE at<?", (now - 86400,))
        now = time.time()
        async with self.transaction():
            await self.groups.prune_in_transaction(now)
            await self.db.execute("DELETE FROM bot_turns WHERE expires<?", (now,))
            await self.db.execute("DELETE FROM bot_authorized_events WHERE expires<?", (now,))
            await self.db.execute("DELETE FROM bot_dialogue_windows WHERE expires<?", (now,))
            await self.db.execute(
                "DELETE FROM bot_interactions WHERE permit_expires<? AND cooldown_until<?",
                (now, now),
            )
            await self.db.execute("DELETE FROM memory WHERE expires<?", (now,))
            await self.db.execute("DELETE FROM counters WHERE expires<?", (now,))
            await self.db.execute(
                "DELETE FROM jobs WHERE created<? AND status != 'working'", (now - 86400,)
            )
            await self.db.execute("DELETE FROM outbox WHERE created<?", (now - 86400,))
            await self.db.execute("DELETE FROM reports WHERE created<?", (now - 604800,))
            # Per-UP bounded history; avoid indefinitely accumulating public IDs.
            for row in await self.all("SELECT id FROM subscriptions"):
                await self.db.execute(
                    "DELETE FROM seen WHERE subscription=? AND bvid NOT IN "
                    "(SELECT bvid FROM seen WHERE subscription=? "
                    "ORDER BY created DESC LIMIT 500)",
                    (row[0], row[0]),
                )
            cutoff = datetime.fromtimestamp(now - 32 * 86400, UTC).date().isoformat()
            ledger_cur = await self.db.execute("DELETE FROM ledger WHERE day<?", (cutoff,))
            if ledger_cur.rowcount:
                await self.db.execute(
                    "DELETE FROM ledger_attribution WHERE id NOT IN (SELECT id FROM ledger)"
                )
                await self.db.execute(
                    "DELETE FROM ledger_work WHERE id NOT IN (SELECT id FROM ledger)"
                )
                await self.db.execute(
                    "DELETE FROM ledger_usage WHERE id NOT IN (SELECT id FROM ledger)"
                )
                await self.db.execute(
                    "DELETE FROM ledger_thinking WHERE id NOT IN (SELECT id FROM ledger)"
                )
                await self.db.execute(
                    "DELETE FROM ledger_times WHERE id NOT IN (SELECT id FROM ledger)"
                )
                await self.db.execute(
                    "DELETE FROM ledger_provider WHERE id NOT IN (SELECT id FROM ledger)"
                )

    async def prune_auxiliary(
        self,
        now: float | None = None,
        *,
        video_retention_days: int = 30,
        aux_retention_days: int = 60,
    ) -> dict[str, int]:
        """Prune old rows from optional subsystem tables when present in this SQLite file."""
        ts = time.time() if now is None else float(now)
        video_cutoff = ts - max(1, int(video_retention_days)) * 86400.0
        aux_cutoff = ts - max(1, int(aux_retention_days)) * 86400.0
        counts = {
            "colab_jobs": 0,
            "voice_companion_sessions": 0,
            "video_watch_attempts": 0,
            "bili_patrol_runs": 0,
            "bili_actions": 0,
        }
        queries: tuple[tuple[str, str, str, tuple[float, ...]], ...] = (
            (
                "colab_jobs",
                "SELECT 1 FROM colab_jobs "
                "WHERE status IN ('succeeded','failed','cancelled','timed_out','orphaned') "
                "AND COALESCE(finished_at, updated_at, created_at)<? LIMIT 1",
                "DELETE FROM colab_jobs "
                "WHERE status IN ('succeeded','failed','cancelled','timed_out','orphaned') "
                "AND COALESCE(finished_at, updated_at, created_at)<?",
                (aux_cutoff,),
            ),
            (
                "voice_companion_sessions",
                "SELECT 1 FROM voice_companion_sessions "
                "WHERE COALESCE(NULLIF(ended_at, 0), started_at)<? LIMIT 1",
                "DELETE FROM voice_companion_sessions "
                "WHERE COALESCE(NULLIF(ended_at, 0), started_at)<?",
                (aux_cutoff,),
            ),
            (
                "video_watch_attempts",
                "SELECT 1 FROM video_watch_attempts WHERE created<? LIMIT 1",
                "DELETE FROM video_watch_attempts WHERE created<?",
                (video_cutoff,),
            ),
            (
                "bili_patrol_runs",
                "SELECT 1 FROM bili_patrol_runs WHERE created<? LIMIT 1",
                "DELETE FROM bili_patrol_runs WHERE created<?",
                (aux_cutoff,),
            ),
            (
                "bili_actions",
                "SELECT 1 FROM bili_actions WHERE created<? LIMIT 1",
                "DELETE FROM bili_actions WHERE created<?",
                (aux_cutoff,),
            ),
        )
        async with self.lock:
            tables = {
                row[0]
                for row in await self.all("SELECT name FROM sqlite_master WHERE type='table'")
            }
            active_queries = []
            for table, check_sql, delete_sql, params in queries:
                if table in tables and await self.one(check_sql, params):
                    active_queries.append((table, delete_sql, params))
        if not active_queries:
            return counts
        async with self.transaction():
            for table, delete_sql, params in active_queries:
                cur = await self.db.execute(delete_sql, params)
                counts[table] = max(0, int(cur.rowcount or 0))
        return counts

    async def wal_checkpoint(self, mode: str = "TRUNCATE") -> tuple[int, int, int] | None:
        """Run PRAGMA wal_checkpoint(mode) outside an explicit transaction."""
        normalized = str(mode or "TRUNCATE").upper()
        if normalized not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError("invalid_wal_checkpoint_mode")
        async with self.lock:
            row = await self.one(f"PRAGMA wal_checkpoint({normalized})")
        if row is None:
            return None
        return (int(row[0]), int(row[1]), int(row[2]))

    async def _table_exists_unlocked(self, name: str) -> bool:
        row = await self.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        )
        return row is not None

    async def dashboard_snapshot(
        self, day_utc: str, minute_key: str
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Return (daily_metrics, minute_requests, budget_circuit_open) atomically."""
        async with self.lock:
            metrics = await self.all(
                "SELECT code,source,n FROM daily_metrics WHERE day=?", (day_utc,)
            )
            count = await self.one("SELECT n FROM counters WHERE key=?", (minute_key,))
            circuit = bool(await self.one("SELECT 1 FROM meta WHERE key='budget_overrun'"))
        return [dict(row) for row in metrics], int(count[0]) if count else 0, circuit

    async def recent_audit_events(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent audit events ordered newest-first."""
        async with self.lock:
            rows = await self.all(
                "SELECT at,code,source,diagnostics FROM audit_events ORDER BY id DESC LIMIT ?",
                (int(limit),),
            )
        return [dict(row) for row in rows]

    async def live_watches(self) -> list[dict[str, Any]]:
        """List configured Bilibili live room watches."""
        async with self.lock:
            rows = await self.all("SELECT room_id,last_status,next_poll FROM live_watches")
        return [dict(row) for row in rows]

    async def add_live_watch(self, room_id: str, target: Message) -> None:
        """Insert a live room watch if it does not already exist."""
        async with self.transaction():
            await self.db.execute(
                "INSERT OR IGNORE INTO live_watches(room_id,target) VALUES (?,?)",
                (room_id, self.vault.seal("live:" + room_id, target.model_dump())),
            )

    async def remove_live_watch(self, room_id: str) -> None:
        """Delete a live room watch by room_id."""
        async with self.transaction():
            await self.db.execute("DELETE FROM live_watches WHERE room_id=?", (room_id,))

    async def recent_diary_sync_rows(self, limit: int = 8) -> list[dict[str, Any]]:
        """Return recent roaming diary days joined with Drive sync metadata."""
        async with self.lock:
            if not (
                await self._table_exists_unlocked("roaming_days")
                and await self._table_exists_unlocked("roaming_sync")
            ):
                return []
            rows = await self.all(
                "SELECT d.day,s.slot,COALESCE(s.next_attempt,0) AS next_attempt,"
                "COALESCE(s.failures,0) AS failures,s.last_error,s.last_success "
                "FROM roaming_days d LEFT JOIN roaming_sync s ON d.day=s.day "
                "ORDER BY d.day DESC LIMIT ?",
                (int(limit),),
            )
        return [dict(row) for row in rows]

    async def active_bot_dialogue_windows(
        self, now: float, authorized_by: str
    ) -> list[dict[str, Any]]:
        """Return unexpired bot dialogue windows authorized by the given owner key."""
        async with self.lock:
            rows = await self.all(
                "SELECT scope,target,used,expires,permit_until FROM bot_dialogue_windows "
                "WHERE expires>? AND authorized_by=?",
                (now, authorized_by),
            )
        return [dict(row) for row in rows]

    async def recent_scheduled_intents(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return recent scheduled_intents rows, or [] when table is absent."""
        async with self.lock:
            if not await self._table_exists_unlocked("scheduled_intents"):
                return []
            rows = await self.all(
                "SELECT id, created_at, execute_after, expire_at, target_module, target_scope, "
                "action_type, mood, gate_condition_json, intent_note_json, status, updated_at, "
                "action_name,source_module,source_event_id,origin,result_reason,shadow_result "
                "FROM scheduled_intents ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            )
        return [dict(row) for row in rows]

    async def recent_global_events(self, limit: int = 40) -> list[dict[str, Any]]:
        """Return recent global_events rows, or [] when table is absent."""
        async with self.lock:
            if not await self._table_exists_unlocked("global_events"):
                return []
            rows = await self.all(
                "SELECT id, created_at, source_module, event_type, importance, consumed, "
                "payload_json FROM global_events ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            )
        return [dict(row) for row in rows]

    async def latest_proactive_activity_at(self) -> float:
        """Return latest sent/delivered owner DM or completed proactive intent timestamp."""
        async with self.lock:
            candidates: list[float] = []
            if await self._table_exists_unlocked("pending_owner_dms"):
                row = await self.one(
                    "SELECT MAX(COALESCE(sent_at, created)) FROM pending_owner_dms "
                    "WHERE status IN ('sent','delivered')"
                )
                if row and row[0]:
                    candidates.append(float(row[0]))
            if await self._table_exists_unlocked("scheduled_intents"):
                row = await self.one(
                    "SELECT MAX(updated_at) FROM scheduled_intents "
                    "WHERE status='done' AND target_scope!=''"
                )
                if row and row[0]:
                    candidates.append(float(row[0]))
        return max(candidates) if candidates else 0.0

    async def recent_life_rule_receipts(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return recent life_rule_receipts rows, or [] when table is absent."""
        async with self.lock:
            if not await self._table_exists_unlocked("life_rule_receipts"):
                return []
            rows = await self.all(
                "SELECT rule_id,event_id,outcome,intent_id,created_at FROM life_rule_receipts "
                "ORDER BY created_at DESC,rowid DESC LIMIT ?",
                (int(limit),),
            )
        return [dict(row) for row in rows]

    async def scheduled_intent_status(self, intent_id: str) -> str | None:
        """Return status of a scheduled_intents row, or None if missing/table absent."""
        async with self.lock:
            if not await self._table_exists_unlocked("scheduled_intents"):
                return None
            row = await self.one(
                "SELECT status FROM scheduled_intents WHERE id=?",
                (intent_id,),
            )
        return str(row["status"]) if row is not None else None

    async def get_admin_config_blob(self, key: str) -> bytes | None:
        """Read a raw sealed payload blob from admin_config by key."""
        async with self.lock:
            row = await self.one("SELECT payload FROM admin_config WHERE key=?", (key,))
        if row is None or not row[0]:
            return None
        return bytes(row[0])

    async def set_admin_config_blob(self, key: str, payload: bytes) -> None:
        """Persist a sealed payload blob in admin_config inside a durable transaction."""
        async with self.transaction():
            await self.db.execute(
                "INSERT INTO admin_config VALUES (?,?) ON CONFLICT(key) "
                "DO UPDATE SET payload=excluded.payload",
                (key, payload),
            )

    async def delete_admin_config(self, key: str) -> None:
        """Delete a key from admin_config inside a durable transaction."""
        async with self.transaction():
            await self.db.execute("DELETE FROM admin_config WHERE key=?", (key,))
