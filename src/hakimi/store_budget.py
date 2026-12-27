"""Budget ledger, cost accounting, settlement, and usage aggregation store."""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING, Any

from . import model_accounting
from .budget_policy import BudgetConfig
from .security import Rejected
from .thinking_policy import INTERACTION_LANES, PRIMARY_MODELS
from .usage_accounting import TokenUsage
from .work_usage import reservation_work

if TYPE_CHECKING:
    from .store import Store

VALID_PROVIDERS = frozenset({"gemini_paid", "gemini_free", "vertex_paid"})
log = logging.getLogger("hakimi")

# Bounded tolerance for tiny per-call reservation estimation drift (<= 5% and <= $0.005).
# Zero-reserved paid calls and larger overruns always latch the hard circuit breaker.
_MINOR_OVERRUN_MIN_TOLERANCE_MICRO = 1_000
_MINOR_OVERRUN_MAX_TOLERANCE_MICRO = 5_000
_MINOR_OVERRUN_REL_DIVISOR = 20


def _overrun_trips_circuit(reserved: int, amount: int) -> bool:
    if amount <= reserved:
        return False
    if reserved <= 0:
        return True
    tolerance = min(
        _MINOR_OVERRUN_MAX_TOLERANCE_MICRO,
        max(_MINOR_OVERRUN_MIN_TOLERANCE_MICRO, reserved // _MINOR_OVERRUN_REL_DIVISOR),
    )
    return (amount - reserved) > tolerance


def _parse_budget_overrun_value(raw: Any) -> dict[str, Any]:
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {}
    if not isinstance(raw, str):
        return {}
    raw_str = raw.strip()
    if not raw_str or raw_str == "1":
        return {}
    try:
        parsed = json.loads(raw_str)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


_USAGE_TOKEN_KEYS = (
    "calls",
    "known_usage_calls",
    "input_tokens",
    "output_tokens",
    "thought_tokens",
    "cached_tokens",
    "interaction_calls",
    "interaction_input_tokens",
    "cache_known_calls",
    "cache_known_input_tokens",
    "thought_known_calls",
)


def _resolve_provider(provider: str | None) -> str:
    if provider is None:
        return "gemini_paid"
    if provider not in VALID_PROVIDERS:
        raise Rejected("invalid_provider")
    return provider


def microdollars(value: Decimal) -> int:
    return int((value * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


def _classify_usage_category(lane: str, work_kind: str, subject: str) -> str:
    kind = (work_kind or "").strip()
    if kind.startswith("embedding."):
        return "embedding"
    if lane == "chat":
        return "voice_companion" if kind.startswith("voice.companion") else "chat"
    if lane == "proactive":
        return _classify_proactive_category(kind, subject)
    if lane == "patrol":
        return "patrol_diary" if kind.startswith("diary.") else "patrol"
    if lane in ("memory", "memory_flex", "admin"):
        return lane
    return lane


def _classify_proactive_category(kind: str, subject: str) -> str:
    if kind == "dreams.prose":
        return "dreams"
    if kind.startswith("world.plan"):
        return "world_plan"
    if (
        kind.startswith("mc.")
        or kind.startswith("plugin.minecraft")
        or subject == "plugin:minecraft"
    ):
        return "minecraft"
    if kind.startswith("qq.speak") or kind.endswith(".speak"):
        return "qq_proactive"
    if kind.startswith(("qq.owner_digest", "social.owner_digest")):
        return "owner_digest"
    if kind.startswith("screen.watch"):
        return "screen_watch"
    if kind.startswith("voice.companion"):
        return "voice_companion"
    return "proactive_other"


@dataclass(frozen=True)
class DigestReviewCredit:
    """One local authorization for a daily digest's mandatory Decisions output review."""

    id: str
    usd: Decimal


class BudgetLedgerStore:
    """Budget configuration, reservation/settlement ledger, reconciliation, and usage stats."""

    def __init__(self, store: Store) -> None:
        self._store = store

    @staticmethod
    def _periods(day: str) -> tuple[str, str, str]:
        return ("day:" + day, "month:" + day[:7], "lifetime")

    async def _initialize_usage_aggregates(self) -> None:
        """Migration counts only retained rows; pruned token/call history is unknown."""
        store = self._store
        if await store.one("SELECT 1 FROM meta WHERE key='usage_history_v1'"):
            return
        total = (await store.one("SELECT amount FROM budget_totals WHERE singleton=1"))[0]
        retained, calls = await store.one("SELECT COALESCE(SUM(amount),0),COUNT(*) FROM ledger")
        for row in await store.all(
            "SELECT day,SUM(amount) AS amount,COUNT(*) AS n FROM ledger GROUP BY day"
        ):
            for period in ("day:" + row["day"], "month:" + row["day"][:7]):
                await store.db.execute(
                    "INSERT INTO usage_aggregates(period,charged_amount,calls) VALUES (?,?,?) "
                    "ON CONFLICT(period) DO UPDATE SET "
                    "charged_amount=charged_amount+excluded.charged_amount,"
                    "calls=calls+excluded.calls",
                    (period, row["amount"], row["n"]),
                )
        await store.db.execute(
            "INSERT INTO usage_aggregates(period,charged_amount,calls) VALUES ('lifetime',?,?)",
            (total, calls),
        )
        history = {
            "since_utc": store._utc_now().isoformat(),
            "legacy_unattributed_microdollars": max(0, total - retained),
            # An old DB may have pruned zero-cost rows too; totals alone cannot prove completeness.
            "lifetime_call_count_complete": not bool(
                await store.one("SELECT 1 FROM meta WHERE key='key_check'")
            ),
        }
        await store.db.execute(
            "INSERT INTO meta VALUES ('usage_history_v1',?)",
            (store.vault.seal("usage-history", history),),
        )

    def _reconciled_unknown_microdollars(
        self, lane: str, model_lane: str | None, reserved: int
    ) -> int:
        if reserved <= 0:
            return 0
        s = self._store.s
        if model_lane in {"hydrogen", "interaction", "chat"}:
            in_rate, out_rate = s.chat_input_usd_per_m, s.chat_output_usd_per_m
            if lane == "search":
                fixed_ceiling = microdollars(
                    (Decimal(16000) * in_rate + Decimal(4096) * out_rate) / 1_000_000
                    + Decimal("0.14")
                )
                text_part = max(0, reserved - fixed_ceiling) // 3
                est = text_part + microdollars(
                    (Decimal(2048) * in_rate + Decimal(256) * out_rate) / 1_000_000
                    + Decimal("0.014")
                )
                return max(1, min(reserved, est))
        elif model_lane == "memory_flex":
            out_rate = s.chat_output_usd_per_m / 2
        elif model_lane == "carbon":
            out_rate = s.carbon_output_usd_per_m
        else:
            return reserved
        cap_micro = 0
        for cap in (16384, 8192, 4096):
            candidate = microdollars(Decimal(cap) * out_rate / 1_000_000)
            if reserved > candidate + 1000:
                cap_micro = candidate
                break
        input_part = max(0, reserved - cap_micro) // 3
        out_part = microdollars(Decimal(256) * out_rate / 1_000_000)
        return max(1, min(reserved, input_part + out_part))

    async def _adjust_period_aggregates_tx(
        self,
        day: str,
        model_lane: str | None,
        thinking_level: str | None,
        d_amount: int,
        d_est: int,
        *,
        d_est_calls: int | None = None,
    ) -> None:
        db = self._store.db
        lane_key = model_accounting.lane_name(model_lane)
        thinking_key = model_accounting.thinking_name(thinking_level, lane_key)
        est_calls_clause = (
            ",estimated_calls=MAX(0,estimated_calls+?)" if d_est_calls is not None else ""
        )
        base_args: tuple[int, ...] = (
            (d_amount, d_est, d_est_calls) if d_est_calls is not None else (d_amount, d_est)
        )
        set_clause = (
            "SET charged_amount=MAX(0,charged_amount+?),"
            f"estimated_amount=MAX(0,estimated_amount+?){est_calls_clause}"
        )
        for period in self._periods(day):
            await db.execute(
                f"UPDATE usage_aggregates {set_clause} WHERE period=?",
                (*base_args, period),
            )
            await db.execute(
                f"UPDATE model_usage_aggregates {set_clause} WHERE period=? AND model_lane=?",
                (*base_args, period, lane_key),
            )
            await db.execute(
                f"UPDATE thinking_usage_aggregates {set_clause} "
                "WHERE period=? AND model_lane=? AND thinking_level=?",
                (*base_args, period, lane_key, thinking_key),
            )

    def _reconcile_bill_row_target(self, row: Any) -> tuple[int, int | None]:
        status = row["status"]
        amount = row["amount"]
        reserved = row["reserved"]
        est = row["estimated_amount"]
        if status == "settled":
            if est is not None and 0 <= est <= amount:
                return est, est
            if est is None and (amount < reserved or row["input_tokens"] is not None):
                return amount, amount
            return amount, est
        if status == "unknown" and amount == reserved > 0:
            return (
                self._reconciled_unknown_microdollars(row["lane"], row["model_lane"], reserved),
                est,
            )
        return amount, est

    async def _reconcile_bill_aligned_v1(self) -> None:
        store = self._store
        async with store.transaction():
            if await store.one("SELECT 1 FROM meta WHERE key='bill_aligned_v1'"):
                return
            rows = await store.all(
                "SELECT l.id,l.day,l.lane,l.reserved,l.amount,l.status,"
                "u.id AS uid,u.input_tokens,u.estimated_amount,"
                "COALESCE(t.model_lane,u.model_lane,a.model_lane) AS model_lane,"
                "t.thinking_level AS thinking_level "
                "FROM ledger l "
                "LEFT JOIN ledger_usage u ON u.id=l.id "
                "LEFT JOIN ledger_attribution a ON a.id=l.id "
                "LEFT JOIN ledger_thinking t ON t.id=l.id "
                "WHERE l.status<>'reserved'"
            )
            for row in rows:
                amount = row["amount"]
                est = row["estimated_amount"]
                new_amount, new_est = self._reconcile_bill_row_target(row)
                d_amount = new_amount - amount
                d_est = (new_est or 0) - (est or 0)
                d_est_calls = int(new_est is not None) - int(est is not None)
                if not (d_amount or d_est or d_est_calls):
                    continue
                if d_amount:
                    await store.db.execute(
                        "UPDATE ledger SET amount=? WHERE id=?", (new_amount, row["id"])
                    )
                    await store.db.execute(
                        "UPDATE budget_totals SET amount=MAX(0,amount+?)", (d_amount,)
                    )
                if d_est or d_est_calls:
                    if row["uid"] is not None:
                        await store.db.execute(
                            "UPDATE ledger_usage SET estimated_amount=? WHERE id=?",
                            (new_est, row["id"]),
                        )
                    elif new_est is not None:
                        await store.db.execute(
                            "INSERT INTO ledger_usage VALUES (?,NULL,NULL,NULL,NULL,?,?)",
                            (row["id"], row["model_lane"], new_est),
                        )
                await self._adjust_period_aggregates_tx(
                    row["day"],
                    row["model_lane"],
                    row["thinking_level"],
                    d_amount,
                    d_est,
                    d_est_calls=d_est_calls,
                )
            await store.db.execute("INSERT INTO meta VALUES ('bill_aligned_v1','1')")

    async def _reconcile_search_unbilled_v1(self) -> None:
        store = self._store
        async with store.transaction():
            if await store.one("SELECT 1 FROM meta WHERE key='search_unbilled_v1'"):
                return
            rows = await store.all(
                "SELECT l.id,l.day,l.reserved,l.amount,u.estimated_amount,"
                "COALESCE(t.model_lane,u.model_lane,a.model_lane) AS model_lane,"
                "t.thinking_level AS thinking_level "
                "FROM ledger l "
                "LEFT JOIN ledger_usage u ON u.id=l.id "
                "LEFT JOIN ledger_attribution a ON a.id=l.id "
                "LEFT JOIN ledger_thinking t ON t.id=l.id "
                "WHERE l.lane='search'"
            )
            for row in rows:
                d_amount = -int(row["amount"] or 0)
                est = row["estimated_amount"]
                d_est = -int(est) if est is not None else 0
                if d_amount:
                    await store.db.execute(
                        "UPDATE budget_totals SET amount=MAX(0,amount+?)", (d_amount,)
                    )
                if row["reserved"] or row["amount"]:
                    await store.db.execute(
                        "UPDATE ledger SET amount=0,reserved=0 WHERE id=?", (row["id"],)
                    )
                if est:
                    await store.db.execute(
                        "UPDATE ledger_usage SET estimated_amount=0 WHERE id=?", (row["id"],)
                    )
                if d_amount or d_est:
                    await self._adjust_period_aggregates_tx(
                        row["day"],
                        row["model_lane"],
                        row["thinking_level"],
                        d_amount,
                        d_est,
                    )
            await store.db.execute("INSERT INTO meta VALUES ('search_unbilled_v1','1')")

    async def _load_budget_config(self) -> None:
        store = self._store
        async with store.lock:
            row = await store.one("SELECT payload FROM admin_config WHERE key='budget'")
        if row:
            saved = store.vault.open("admin:budget", row[0])
            merged = (
                {**store.env_budget.model_dump(mode="json"), **saved}
                if isinstance(saved, dict)
                else saved
            )
            self._apply_budget(BudgetConfig.model_validate(merged))
            store.budget_overridden = True

    def _apply_budget(self, value: BudgetConfig) -> None:
        # Update all fields synchronously without await so readers never see a torn snapshot.
        s = self._store.s
        for name in BudgetConfig.model_fields:
            setattr(s, name, getattr(value, name))

    async def budget_config_status(self) -> dict[str, Any]:
        store = self._store
        async with store.lock:
            return {
                "config": BudgetConfig.from_settings(store.s).model_dump(mode="json"),
                "environment": store.env_budget.model_dump(mode="json"),
                "source": "admin" if store.budget_overridden else "env",
            }

    async def set_budget_config(self, value: BudgetConfig | None) -> dict[str, Any]:
        store = self._store
        if value is not None and not isinstance(value, BudgetConfig):
            raise ValueError("Expected a validated BudgetConfig")
        async with store.transaction():
            if value is None:
                await store.db.execute("DELETE FROM admin_config WHERE key='budget'")
            else:
                await store.db.execute(
                    "INSERT INTO admin_config VALUES ('budget',?) ON CONFLICT(key) "
                    "DO UPDATE SET payload=excluded.payload",
                    (store.vault.seal("admin:budget", value.model_dump(mode="json")),),
                )
        self._apply_budget(value or store.env_budget)
        store.budget_overridden = value is not None
        return await self.budget_config_status()

    async def _read_manual_balance_unlocked(self) -> dict | None:
        store = self._store
        row = await store.one("SELECT payload FROM admin_config WHERE key='account_balance'")
        if not row:
            return None
        return store.vault.open("admin:account_balance", row[0])

    @staticmethod
    def _gcp_hard_stop_exhausted(gcp: Any, manual_set_micro: int | None) -> bool:
        if gcp is None or not callable(getattr(gcp, "hard_stop_exhausted", None)):
            return False
        try:
            return bool(gcp.hard_stop_exhausted(manual_set_micro=manual_set_micro))
        except TypeError:
            return bool(gcp.hard_stop_exhausted())

    async def _sync_gcp_balance_unlocked(self, gcp: Any, set_micro: int | None) -> None:
        if gcp is None:
            return
        sync_local = getattr(gcp, "sync_local_spend_unlocked", None)
        if callable(sync_local):
            await sync_local(self._paid_spend_since_unlocked)
        if hasattr(gcp, "set_manual_balance_microdollars"):
            gcp.set_manual_balance_microdollars(set_micro)

    @staticmethod
    def _resolve_balance_mode(
        manual_configured: bool,
        set_micro: int | None,
        manual_remaining_micro: int | None,
        gcp_synced: bool,
        gcp_signed_micro: int | None,
    ) -> tuple[str, int | None]:
        if (
            manual_configured
            and gcp_synced
            and set_micro is not None
            and gcp_signed_micro is not None
        ):
            return "merged", max(0, gcp_signed_micro + set_micro)
        if gcp_synced and gcp_signed_micro is not None:
            return "gcp", max(0, gcp_signed_micro)
        if manual_configured:
            return "manual", manual_remaining_micro
        return "none", None

    async def _account_balance_unlocked(self) -> dict:
        store = self._store
        total = (await store.one("SELECT amount FROM budget_totals WHERE singleton=1"))[0]
        data = await self._read_manual_balance_unlocked()
        manual_configured = data is not None
        set_micro: int | None = None
        spent_since = 0
        manual_remaining_micro: int | None = None
        updated_at = None
        if data is not None:
            set_micro = int(data["set_microdollars"])
            base_total = int(data["baseline_total_microdollars"])
            spent_since = max(0, total - base_total)
            manual_remaining_micro = max(0, set_micro - spent_since)
            updated_at = data.get("updated_at")

        gcp = getattr(store.runtime, "gcp_billing", None)
        await self._sync_gcp_balance_unlocked(gcp, set_micro)

        gcp_details = (
            gcp.bigquery_balance_details()
            if gcp is not None and hasattr(gcp, "bigquery_balance_details")
            else {"synced": False}
        )
        gcp_synced = bool(gcp_details.get("synced"))
        gcp_signed_micro = (
            int(gcp_details["signed_microdollars"])
            if gcp_synced and gcp_details.get("signed_microdollars") is not None
            else None
        )
        mode, remaining_micro = self._resolve_balance_mode(
            manual_configured,
            set_micro,
            manual_remaining_micro,
            gcp_synced,
            gcp_signed_micro,
        )
        exhausted = self._gcp_hard_stop_exhausted(gcp, set_micro) if gcp_synced else False

        return {
            "configured": mode != "none",
            "mode": mode,
            "remaining_microdollars": remaining_micro,
            "remaining_usd": (
                f"{Decimal(remaining_micro) / Decimal(1_000_000):.4f}"
                if remaining_micro is not None
                else None
            ),
            "set_microdollars": set_micro,
            "set_usd": (
                f"{Decimal(set_micro) / Decimal(1_000_000):.2f}" if set_micro is not None else None
            ),
            "spent_since_set_microdollars": spent_since,
            "updated_at": updated_at,
            "manual_configured": manual_configured,
            "manual_remaining_usd": (
                f"{Decimal(manual_remaining_micro) / Decimal(1_000_000):.4f}"
                if manual_remaining_micro is not None
                else None
            ),
            "gcp_synced": gcp_synced,
            "gcp_settled_remaining_usd": (
                gcp_details.get("settled_remaining_usd") if gcp_synced else None
            ),
            "gcp_unsettled_local_usd": (
                gcp_details.get("unsettled_local_usd") if gcp_synced else None
            ),
            "gcp_realtime_remaining_usd": (
                gcp_details.get("realtime_remaining_usd") if gcp_synced else None
            ),
            "exhausted": exhausted,
        }

    async def account_balance_status(self) -> dict:
        async with self._store.lock:
            return await self._account_balance_unlocked()

    async def set_account_balance(self, balance_usd: Decimal) -> dict:
        store = self._store
        if (
            not isinstance(balance_usd, Decimal)
            or not balance_usd.is_finite()
            or not Decimal(0) <= balance_usd <= Decimal("100000")
        ):
            raise Rejected("invalid_budget_amount")
        async with store.transaction():
            total = (await store.one("SELECT amount FROM budget_totals WHERE singleton=1"))[0]
            payload = {
                "set_microdollars": microdollars(balance_usd),
                "baseline_total_microdollars": int(total),
                "updated_at": time.time(),
            }
            await store.db.execute(
                "INSERT INTO admin_config VALUES ('account_balance',?) ON CONFLICT(key) "
                "DO UPDATE SET payload=excluded.payload",
                (store.vault.seal("admin:account_balance", payload),),
            )
            return await self._account_balance_unlocked()

    async def clear_account_balance(self) -> dict:
        store = self._store
        async with store.transaction():
            await store.db.execute("DELETE FROM admin_config WHERE key='account_balance'")
            return await self._account_balance_unlocked()

    async def _charge_aggregates(self, day: str, delta: int, calls: int = 0) -> None:
        db = self._store.db
        for period in self._periods(day):
            await db.execute(
                "INSERT INTO usage_aggregates(period,charged_amount,calls) VALUES (?,?,?) "
                "ON CONFLICT(period) DO UPDATE SET "
                "charged_amount=charged_amount+excluded.charged_amount,"
                "calls=calls+excluded.calls",
                (period, delta, calls),
            )

    async def _calendar_carry(self, period: str) -> int:
        row = await self._store.one(
            "SELECT amount FROM budget_calendar_carry WHERE period=?", (period,)
        )
        return row[0] if row else 0

    async def _paid_spend_since_unlocked(self, since_ts: float) -> int:
        row = await self._store.one(
            "SELECT COALESCE(SUM(l.amount),0) FROM ledger l "
            "JOIN ledger_times t ON t.id=l.id "
            "WHERE l.lane<>'search' AND l.status<>'reserved' AND t.created>?",
            (float(since_ts or 0),),
        )
        return int(row[0] or 0) if row else 0

    async def paid_spend_since(self, since_ts: float) -> int:
        async with self._store.lock:
            return await self._paid_spend_since_unlocked(since_ts)

    def _user_budget_multiplier(self, subject: str) -> Decimal:
        aff = getattr(self._store.runtime, "affection", None)
        if aff is None or not hasattr(aff, "budget_multiplier_for_subject"):
            return Decimal("1")
        raw_mult = aff.budget_multiplier_for_subject(subject)
        return max(
            Decimal("0"),
            raw_mult if isinstance(raw_mult, Decimal) else Decimal(str(raw_mult)),
        )

    async def _budget_refusal(self, day: str, subject: str, lane: str, amount: int) -> str:
        store = self._store
        if await store.one("SELECT 1 FROM meta WHERE key='budget_overrun'"):
            return "circuit"
        if lane == "search":
            return ""
        gcp = getattr(store.runtime, "gcp_billing", None)
        if amount > 0 and gcp is not None:
            manual_data = await self._read_manual_balance_unlocked()
            manual_set_micro = (
                int(manual_data["set_microdollars"]) if manual_data is not None else None
            )
            await self._sync_gcp_balance_unlocked(gcp, manual_set_micro)
            if self._gcp_hard_stop_exhausted(gcp, manual_set_micro):
                return "gcp_credit_exhausted"
        daily_row = await store.one(
            "SELECT charged_amount FROM usage_aggregates WHERE period=?", ("day:" + day,)
        )
        global_total = (daily_row[0] if daily_row else 0) + await self._calendar_carry("day:" + day)
        if store.s.daily_usd <= 0 or global_total + amount > microdollars(store.s.daily_usd):
            return "daily"
        month = await store.one(
            "SELECT charged_amount FROM usage_aggregates WHERE period=?", ("month:" + day[:7],)
        )
        monthly_total = (month[0] if month else 0) + await self._calendar_carry("month:" + day[:7])
        monthly_limit = microdollars(getattr(store.s, "monthly_usd", Decimal("40")))
        if monthly_limit <= 0 or monthly_total + amount > monthly_limit:
            return "monthly"
        personal = (
            await store.one(
                "SELECT COALESCE(SUM(amount),0) FROM budget_commitments WHERE day=? AND subject=?",
                (day, subject),
            )
        )[0]
        user_mult = self._user_budget_multiplier(subject)
        if personal + amount > microdollars(store.s.user_daily_usd * user_mult):
            return "user_daily"
        extra_limit = {
            "patrol": store.s.patrol_daily_usd,
            "memory": store.s.memory_daily_usd,
            "admin": store.s.admin_daily_usd,
            "proactive": store.s.proactive_daily_usd,
        }.get(lane)
        if extra_limit is None:
            return ""
        lane_total = (
            await store.one(
                "SELECT COALESCE(SUM(amount),0) FROM budget_commitments WHERE day=? AND lane=?",
                (day, lane),
            )
        )[0]
        if lane_total + amount > microdollars(extra_limit):
            return f"{lane}_daily"
        return ""

    async def can_reserve(self, subject: str, lane: str, usd: Decimal) -> bool:
        if not isinstance(usd, Decimal) or not usd.is_finite() or usd < 0:
            return False
        day = self._store.local_now().date().isoformat()
        amount = microdollars(usd)
        async with self._store.lock:
            return not await self._budget_refusal(day, subject, lane, amount)

    async def _release_digest_review_tx(self, hold: Any) -> None:
        db = self._store.db
        await db.execute("DELETE FROM owner_digest_review_holds WHERE id=?", (hold["id"],))
        await db.execute("UPDATE budget_totals SET amount=amount-?", (hold["amount"],))
        await self._charge_aggregates(hold["day"], -hold["amount"])

    async def release_digest_review(self, credit: DigestReviewCredit) -> None:
        store = self._store
        async with store.transaction():
            hold = await store.one(
                "SELECT * FROM owner_digest_review_holds WHERE id=?", (credit.id,)
            )
            if hold:
                await self._release_digest_review_tx(hold)

    async def _prepare_digest_review_tx(
        self,
        digest_review: DigestReviewCredit | None,
        *,
        day: str,
        subject: str,
        lane: str,
        model_lane: str | None,
        resolved_provider: str,
        amount: int,
    ) -> tuple[Any, int]:
        if digest_review is None:
            return None, 0
        if (
            lane != "proactive"
            or (model_lane not in PRIMARY_MODELS and model_lane != "decision")
            or not digest_review.usd.is_finite()
            or digest_review.usd < 0
        ):
            raise Rejected("invalid_digest_review")
        hold = await self._store.one(
            "SELECT * FROM owner_digest_review_holds WHERE id=?", (digest_review.id,)
        )
        if hold and (hold["day"] != day or hold["subject"] != subject):
            raise Rejected("invalid_digest_review")
        if model_lane == "decision":
            if resolved_provider not in {"gemini_paid", "gemini_free"}:
                raise Rejected("invalid_digest_review")
            if not hold or amount > hold["amount"]:
                raise Rejected("digest_review_unfunded")
            # A free first attempt may fall back; only the paid attempt spends the hold.
            if resolved_provider != "gemini_free":
                await self._release_digest_review_tx(hold)
            return hold, 0
        extra = microdollars(digest_review.usd) if hold is None else 0
        return hold, extra

    async def work_cost_tx(self, root_kind: str, day: str) -> tuple[int, int]:
        """Current day and month in microdollars, including outstanding reservations."""
        row = await self._store.one(
            "SELECT COALESCE(SUM(CASE WHEN l.day=? THEN l.amount ELSE 0 END),0), "
            "COALESCE(SUM(l.amount),0) FROM ledger_work w JOIN ledger l ON l.id=w.id "
            "WHERE w.root_kind=? AND l.day BETWEEN ? AND ?",
            (day, root_kind, day[:7] + "-01", day[:7] + "-31"),
        )
        return int(row[0]), int(row[1])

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
        store = self._store
        if not isinstance(usd, Decimal) or not usd.is_finite() or usd < 0:
            raise Rejected("invalid_budget_amount")
        resolved_provider = _resolve_provider(provider)
        now = store.local_now()
        day = now.date().isoformat()
        amount = 0 if lane == "search" else microdollars(usd)
        reservation = uuid.uuid4().hex
        async with store.transaction():
            hold, extra = await self._prepare_digest_review_tx(
                digest_review,
                day=day,
                subject=subject,
                lane=lane,
                model_lane=model_lane,
                resolved_provider=resolved_provider,
                amount=amount,
            )
            if not (digest_review is not None and model_lane == "decision"):
                budget_detail = await self._budget_refusal(day, subject, lane, amount + extra)
                if budget_detail == "circuit":
                    raise Rejected("budget_circuit_open")
                if budget_detail:
                    raise Rejected("budget_exhausted", budget_detail)
            work = reservation_work(lane, reservation)
            if work.limit:
                today, month = await self.work_cost_tx(work.root_kind, day)
                daily_limit = microdollars(work.limit.daily_usd)
                monthly_limit = microdollars(work.limit.monthly_usd)
                if today + amount > daily_limit or month + amount > monthly_limit:
                    raise Rejected("budget_exhausted", "work_limit")
            if digest_review is not None and model_lane != "decision" and hold is None:
                await store.db.execute(
                    "INSERT INTO owner_digest_review_holds VALUES (?,?,?,?)",
                    (digest_review.id, day, subject, extra),
                )
                await store.db.execute("UPDATE budget_totals SET amount=amount+?", (extra,))
                await self._charge_aggregates(day, extra)
            await store.db.execute(
                "INSERT INTO ledger VALUES (?,?,?,?,?,?,'reserved')",
                (reservation, day, subject, lane, amount, amount),
            )
            await store.db.execute(
                "INSERT INTO ledger_work VALUES (?,?,?,?,?)",
                (reservation, work.kind, work.key, work.root_kind, work.root_key),
            )
            await store.db.execute(
                "INSERT INTO ledger_times VALUES (?,?)", (reservation, now.timestamp())
            )
            await store.db.execute(
                "INSERT OR REPLACE INTO ledger_provider VALUES (?,?)",
                (reservation, resolved_provider),
            )
            if model_lane is not None:
                await store.db.execute(
                    "INSERT INTO ledger_attribution VALUES (?,?)",
                    (reservation, model_accounting.lane_name(model_lane)),
                )
            if model_lane is not None or thinking_level is not None:
                lane_key = model_accounting.lane_name(model_lane)
                await store.db.execute(
                    "INSERT OR REPLACE INTO ledger_thinking VALUES (?,?,?)",
                    (
                        reservation,
                        lane_key,
                        model_accounting.thinking_name(thinking_level, lane_key),
                    ),
                )
            await store.db.execute("UPDATE budget_totals SET amount=amount+?", (amount,))
            await self._charge_aggregates(day, amount, 1)
        return reservation

    async def _accumulate_provider_usage(
        self,
        day: str,
        provider: str,
        amount: int,
        estimated: int | None,
        usage: TokenUsage | None,
    ) -> None:
        in_tok = usage.input_tokens if usage else 0
        out_tok = usage.output_tokens if usage else 0
        cached_tok = (usage.cached_tokens or 0) if usage else 0
        thought_tok = (usage.thought_tokens or 0) if usage else 0
        est_amt = estimated or 0
        db = self._store.db
        for period in self._periods(day):
            await db.execute(
                "INSERT INTO provider_usage_aggregates VALUES (?,?,1,?,?,?,?,?,?) "
                "ON CONFLICT(period,provider) DO UPDATE SET calls=calls+1,"
                "charged_amount=charged_amount+excluded.charged_amount,"
                "estimated_amount=estimated_amount+excluded.estimated_amount,"
                "input_tokens=input_tokens+excluded.input_tokens,"
                "output_tokens=output_tokens+excluded.output_tokens,"
                "cached_tokens=cached_tokens+excluded.cached_tokens,"
                "thought_tokens=thought_tokens+excluded.thought_tokens",
                (period, provider, amount, est_amt, in_tok, out_tok, cached_tok, thought_tok),
            )

    @staticmethod
    def _validate_settle_inputs(
        actual: Decimal | None,
        usage: TokenUsage | None,
        discounted_actual: Decimal | None,
        fallback_actual: Decimal | None,
        provider: str | None,
    ) -> tuple[TokenUsage | None, Decimal | None, Decimal | None]:
        if actual is not None and (
            not isinstance(actual, Decimal) or not actual.is_finite() or actual < 0
        ):
            raise Rejected("invalid_budget_amount")
        if provider is not None and provider not in VALID_PROVIDERS:
            raise Rejected("invalid_provider")
        clean_usage = usage if isinstance(usage, TokenUsage) else None
        if (
            not isinstance(discounted_actual, Decimal)
            or not discounted_actual.is_finite()
            or discounted_actual < 0
            or actual is None
            or discounted_actual > actual
        ):
            discounted_actual = None
        if (
            not isinstance(fallback_actual, Decimal)
            or not fallback_actual.is_finite()
            or fallback_actual < 0
        ):
            fallback_actual = None
        return clean_usage, discounted_actual, fallback_actual

    @staticmethod
    def _compute_settlement_amounts(
        row: Any,
        actual: Decimal | None,
        discounted_actual: Decimal | None,
        fallback_actual: Decimal | None,
    ) -> tuple[int, int | None, str, int, bool]:
        if row["lane"] == "search":
            return (
                0,
                0 if actual is not None else None,
                "settled" if actual is not None else "unknown",
                -int(row["amount"] or 0),
                False,
            )
        if actual is not None:
            billable = discounted_actual if discounted_actual is not None else actual
            amount = microdollars(billable)
            return amount, amount, "settled", amount - row["amount"], amount > row["reserved"]
        amount = (
            row["amount"]
            if fallback_actual is None
            else min(row["reserved"], microdollars(fallback_actual))
        )
        return amount, None, "unknown", amount - row["amount"], amount > row["reserved"]

    async def _update_usage_aggregates_tx(
        self, day: str, usage: TokenUsage | None, estimated: int | None
    ) -> None:
        interaction = bool(usage and usage.model_lane in INTERACTION_LANES)
        cache_known = bool(interaction and usage.cached_tokens is not None)
        db = self._store.db
        params_prefix = (
            int(usage is not None),
            usage.input_tokens if usage else 0,
            usage.output_tokens if usage else 0,
            (usage.thought_tokens or 0) if usage else 0,
            usage.cached_tokens if cache_known else 0,
            int(interaction),
            usage.input_tokens if interaction else 0,
            int(cache_known),
            usage.input_tokens if cache_known else 0,
            int(bool(usage and usage.thought_tokens is not None)),
            estimated or 0,
            int(estimated is not None),
        )
        for period in self._periods(day):
            await db.execute(
                "UPDATE usage_aggregates SET known_usage_calls=known_usage_calls+?,"
                "input_tokens=input_tokens+?,output_tokens=output_tokens+?,"
                "thought_tokens=thought_tokens+?,cached_tokens=cached_tokens+?,"
                "interaction_calls=interaction_calls+?,interaction_input_tokens=interaction_input_tokens+?,"
                "cache_known_calls=cache_known_calls+?,cache_known_input_tokens=cache_known_input_tokens+?,"
                "thought_known_calls=thought_known_calls+?,estimated_amount=estimated_amount+?,"
                "estimated_calls=estimated_calls+? WHERE period=?",
                (*params_prefix, period),
            )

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
        # Unknown/ambiguous failures settle via bounded fallback (or keep reserve on crash).
        store = self._store
        usage, discounted_actual, fallback_actual = self._validate_settle_inputs(
            actual, usage, discounted_actual, fallback_actual, provider
        )
        overrun = False
        trip_circuit = False
        overrun_meta: dict[str, Any] | None = None
        async with store.transaction():
            row = await store.one("SELECT * FROM ledger WHERE id=?", (reservation,))
            if row is None or row["status"] != "reserved":
                return
            attribution = await store.one(
                "SELECT model_lane FROM ledger_attribution WHERE id=?", (reservation,)
            )
            thinking_row = await store.one(
                "SELECT model_lane,thinking_level FROM ledger_thinking WHERE id=?",
                (reservation,),
            )
            provider_row = await store.one(
                "SELECT provider FROM ledger_provider WHERE id=?", (reservation,)
            )
            resolved_provider = (
                provider
                or (
                    provider_row[0] if provider_row and provider_row[0] in VALID_PROVIDERS else None
                )
                or "gemini_paid"
            )
            resolved_model_lane = (
                model_lane
                or (usage.model_lane if usage else None)
                or (attribution[0] if attribution else None)
                or (thinking_row[0] if thinking_row else None)
            )
            resolved_thinking = model_accounting.thinking_name(
                thinking_level
                or (usage.thinking_level if usage else None)
                or (thinking_row[1] if thinking_row else None),
                resolved_model_lane,
            )
            amount, estimated, status, delta_amount, overrun = self._compute_settlement_amounts(
                row, actual, discounted_actual, fallback_actual
            )
            await store.db.execute(
                "UPDATE budget_totals SET amount=MAX(0,amount+?)", (delta_amount,)
            )
            await self._charge_aggregates(row["day"], delta_amount)
            await store.db.execute(
                "UPDATE ledger SET amount=?,status=? WHERE id=?",
                (amount, status, reservation),
            )
            await store.db.execute(
                "INSERT INTO ledger_usage VALUES (?,?,?,?,?,?,?)",
                (
                    reservation,
                    usage.input_tokens if usage else None,
                    usage.output_tokens if usage else None,
                    usage.cached_tokens if usage else None,
                    usage.thought_tokens if usage else None,
                    resolved_model_lane,
                    estimated,
                ),
            )
            await self._update_usage_aggregates_tx(row["day"], usage, estimated)
            await store.db.execute(
                "INSERT OR REPLACE INTO ledger_thinking VALUES (?,?,?)",
                (reservation, model_accounting.lane_name(resolved_model_lane), resolved_thinking),
            )
            await store.db.execute(
                "INSERT OR REPLACE INTO ledger_provider VALUES (?,?)",
                (reservation, resolved_provider),
            )
            await model_accounting.accumulate(
                store,
                row["day"],
                resolved_model_lane or (usage.model_lane if usage else None),
                amount,
                estimated,
                {
                    name: getattr(usage, name, None)
                    for name in ("input_tokens", "output_tokens", "cached_tokens", "thought_tokens")
                },
                thinking_level=resolved_thinking,
            )
            await self._accumulate_provider_usage(
                row["day"], resolved_provider, amount, estimated, usage
            )
            if overrun:
                reserved_micro = int(row["reserved"])
                overrun_meta = {
                    "at": time.time(),
                    "day": str(row["day"]),
                    "lane": str(row["lane"]),
                    "model_lane": str(resolved_model_lane or ""),
                    "provider": str(resolved_provider),
                    "reserved": reserved_micro,
                    "amount": int(amount),
                    "overrun": int(amount - reserved_micro),
                }
                trip_circuit = _overrun_trips_circuit(reserved_micro, int(amount))
                if trip_circuit:
                    await store.db.execute(
                        "INSERT OR REPLACE INTO meta VALUES ('budget_overrun',?)",
                        (json.dumps(overrun_meta, separators=(",", ":")),),
                    )
        if trip_circuit:
            try:
                await store.runtime.event("budget_circuit_opened", "system")
            except Exception:
                log.warning("event=budget_circuit_opened_audit_failed")
            raise Rejected("budget_reservation_exceeded")
        if overrun and overrun_meta is not None:
            log.warning(
                "event=budget_reservation_minor_overrun lane=%s model=%s "
                "reserved=%d amount=%d overrun=%d",
                overrun_meta["lane"],
                overrun_meta["model_lane"],
                overrun_meta["reserved"],
                overrun_meta["amount"],
                overrun_meta["overrun"],
            )
            try:
                await store.runtime.event("budget_reservation_minor_overrun", "system")
            except Exception:
                log.warning("event=budget_minor_overrun_audit_failed")

    async def record_cache_usage(self, lane: str, usage: Any) -> None:
        store = self._store
        day = store.local_now().date().isoformat()
        async with store.transaction():
            for period in self._periods(day):
                await store.db.execute(
                    "INSERT INTO cache_aggregates VALUES (?,?,1,?,?) "
                    "ON CONFLICT(period,model_lane) DO UPDATE SET calls=calls+1, "
                    "cached_tokens=cached_tokens+excluded.cached_tokens, "
                    "eligible_input_tokens=eligible_input_tokens+excluded.eligible_input_tokens",
                    (period, lane, usage.cached_tokens, max(1, usage.input_tokens - 2050)),
                )

    async def _usage_categories(self, day: str) -> list[dict[str, Any]]:
        rows = await self._store.all(
            "SELECT l.lane AS lane,"
            " COALESCE(NULLIF(w.root_kind,''), NULLIF(w.kind,''), '') AS work_kind,"
            " l.subject AS subject,"
            " SUM(l.amount) AS amount,"
            " COUNT(*) AS calls "
            "FROM ledger l LEFT JOIN ledger_work w ON w.id=l.id "
            "WHERE l.day=? AND l.lane<>'search' "
            "GROUP BY l.lane, COALESCE(NULLIF(w.root_kind,''), NULLIF(w.kind,''), ''), l.subject",
            (day,),
        )
        buckets: dict[str, dict[str, Any]] = {}
        lane_weights: dict[str, dict[str, list[int]]] = {}
        for row in rows:
            lane = str(row["lane"])
            work_kind = str(row["work_kind"] or "")
            subject = str(row["subject"] or "")
            amount = int(row["amount"] or 0)
            calls = int(row["calls"] or 0)
            category = _classify_usage_category(lane, work_kind, subject)
            entry = buckets.get(category)
            if entry is None:
                entry = {"category": category, "lane": lane, "amount": 0, "calls": 0}
                buckets[category] = entry
                lane_weights[category] = {}
            entry["amount"] += amount
            entry["calls"] += calls
            lw = lane_weights[category].setdefault(lane, [0, 0])
            lw[0] += amount
            lw[1] += calls
        for category, entry in buckets.items():
            weights = lane_weights[category]
            if len(weights) > 1:
                entry["lane"] = max(
                    weights.items(),
                    key=lambda item: (item[1][0], item[1][1], item[0] == "chat", item[0]),
                )[0]
        return sorted(
            buckets.values(),
            key=lambda item: (-item["amount"], -item["calls"], item["category"]),
        )

    async def usage_overview(self) -> dict:
        store = self._store
        day = store.local_now().date().isoformat()
        async with store.lock:
            rows = await store.all(
                "SELECT lane,SUM(amount) AS amount,COUNT(*) AS calls "
                "FROM ledger WHERE day=? AND lane<>'search' GROUP BY lane",
                (day,),
            )
            categories = await self._usage_categories(day)
            statuses = await store.all("SELECT status,COUNT(*) AS n FROM jobs GROUP BY status")
        return {
            "day": day,
            "day_local": day,
            "month_local": day[:7],
            "timezone": store.budget_zone.key,
            "budget_timezone": store.budget_zone.key,
            # Deprecated alias for existing clients; the bucket is now explicitly local.
            "day_utc": day,
            "lanes": [dict(r) for r in rows],
            "categories": categories,
            "jobs": [dict(r) for r in statuses],
        }

    async def _collect_period_usage_unlocked(
        self, label: str, period: str, history: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        store = self._store
        observed = await store.one("SELECT * FROM usage_aggregates WHERE period=?", (period,))
        stats = dict(observed) if observed else {}
        tokens: dict[str, Any] = {key: stats.get(key, 0) for key in _USAGE_TOKEN_KEYS}
        tokens["unknown_usage_calls"] = tokens["calls"] - tokens["known_usage_calls"]
        tokens["cache_hit_ratio"] = (
            tokens["cached_tokens"] / tokens["interaction_input_tokens"]
            if tokens["interaction_input_tokens"]
            else None
        )
        tokens["cache_observed_hit_ratio"] = (
            tokens["cached_tokens"] / tokens["cache_known_input_tokens"]
            if tokens["cache_known_input_tokens"]
            else None
        )
        tokens["cache_coverage_complete"] = (
            tokens["interaction_calls"] == tokens["cache_known_calls"]
            and tokens["unknown_usage_calls"] == 0
            and (label != "lifetime" or history["lifetime_call_count_complete"])
        )
        for key in ("input_tokens", "output_tokens", "cached_tokens", "thought_tokens"):
            tokens["total_" + key] = tokens[key]
        cache_rows = await store.all("SELECT * FROM cache_aggregates WHERE period=?", (period,))
        eligible = sum(r["eligible_input_tokens"] for r in cache_rows)
        tokens["effective_cache_hit_ratio"] = (
            sum(r["cached_tokens"] for r in cache_rows) / eligible if eligible else None
        )
        tokens["effective_cache_calls"] = sum(r["calls"] for r in cache_rows)
        tokens["by_model"] = [
            dict(r)
            for r in await store.all(
                "SELECT * FROM model_usage_aggregates WHERE period=? ORDER BY model_lane",
                (period,),
            )
        ]
        tokens["by_provider"] = [
            dict(r)
            for r in await store.all(
                "SELECT * FROM provider_usage_aggregates WHERE period=? ORDER BY provider",
                (period,),
            )
        ]
        thinking_rows = await store.all(
            "SELECT * FROM thinking_usage_aggregates WHERE period=?", (period,)
        )
        tokens["by_thinking"], tokens["thinking_summary"] = model_accounting.summarize_thinking(
            thinking_rows
        )
        tokens["effective_cache_by_model"] = [
            {
                **dict(r),
                "effective_cache_hit_ratio": r["cached_tokens"]
                / max(1, r["eligible_input_tokens"]),
            }
            for r in cache_rows
        ]
        estimates = stats.get("estimated_calls", 0)
        cost_estimate = {
            "charged_microdollars": stats.get("charged_amount", 0),
            "calendar_carry_microdollars": await self._calendar_carry(period),
            "estimated_microdollars": stats.get("estimated_amount", 0) if estimates else None,
            "estimated_calls": estimates,
            "unknown_estimate_calls": tokens["calls"] - estimates,
            "complete": estimates == tokens["calls"]
            and (label != "lifetime" or history["lifetime_call_count_complete"]),
        }
        return tokens, cost_estimate

    async def usage(self) -> dict:
        store = self._store
        day = store.local_now().date().isoformat()
        async with store.lock:
            rows = await store.all(
                "SELECT lane,SUM(amount) AS amount,COUNT(*) AS calls "
                "FROM ledger WHERE day=? AND lane<>'search' GROUP BY lane",
                (day,),
            )
            categories = await self._usage_categories(day)
            statuses = await store.all("SELECT status,COUNT(*) AS n FROM jobs GROUP BY status")
            token_usage, cost_estimates = {}, {}
            history_row = await store.one("SELECT value FROM meta WHERE key='usage_history_v1'")
            history = store.vault.open("usage-history", history_row[0])
            calendar = await store.one("SELECT value FROM meta WHERE key='budget_calendar_v2'")
            history["calendar"] = store.vault.open("budget-calendar", calendar[0])
            for label, period in zip(
                ("today", "month", "lifetime"), self._periods(day), strict=True
            ):
                (
                    token_usage[label],
                    cost_estimates[label],
                ) = await self._collect_period_usage_unlocked(label, period, history)
            busts = await store.one(
                "SELECT COALESCE(SUM(n),0) FROM daily_metrics "
                "WHERE day=? AND code='cache_prefix_busted' AND source='production'",
                (day,),
            )
            recent_work = [
                dict(row)
                for row in await store.all(
                    "SELECT COALESCE(w.kind,'legacy') AS kind,w.work_id,w.root_kind,w.root_id,"
                    "COUNT(*) AS calls,SUM(l.amount) AS charged_microdollars,"
                    "SUM(u.estimated_amount) AS estimated_microdollars,"
                    "COUNT(u.estimated_amount) AS known_calls "
                    "FROM ledger l LEFT JOIN ledger_work w ON w.id=l.id "
                    "LEFT JOIN ledger_usage u ON u.id=l.id "
                    "LEFT JOIN ledger_times t ON t.id=l.id "
                    "WHERE l.day=? GROUP BY w.kind,w.work_id,w.root_kind,w.root_id "
                    "ORDER BY MAX(t.created) DESC LIMIT 60",
                    (day,),
                )
            ]
        return {
            "cache_health": {
                "target": 0.9,
                "tail_tokens": 2050,
                "prefix_busts_today": busts[0],
            },
            "recent_work": recent_work,
            "day_local": day,
            "month_local": day[:7],
            "timezone": store.budget_zone.key,
            # Deprecated alias for existing clients; the bucket is now explicitly local.
            "day_utc": day,
            "lanes": [dict(r) for r in rows],
            "categories": categories,
            "jobs": [dict(r) for r in statuses],
            "token_usage": token_usage,
            "cost_estimates": cost_estimates,
            "history": history,
        }

    async def budget_status(self) -> dict[str, Any]:
        store = self._store
        day = store.local_now().date().isoformat()
        async with store.lock:
            day_row = await store.one(
                "SELECT charged_amount FROM usage_aggregates WHERE period=?", ("day:" + day,)
            )
            daily_observed = day_row[0] if day_row else 0
            daily_carry = await self._calendar_carry("day:" + day)
            daily = daily_observed + daily_carry
            total = (await store.one("SELECT amount FROM budget_totals WHERE singleton=1"))[0]
            month = await store.one(
                "SELECT charged_amount FROM usage_aggregates WHERE period=?", ("month:" + day[:7],)
            )
            monthly_observed = month[0] if month else 0
            monthly_carry = await self._calendar_carry("month:" + day[:7])
            monthly = monthly_observed + monthly_carry
            circuit_row = await store.one("SELECT value FROM meta WHERE key='budget_overrun'")
            circuit = circuit_row is not None
            circuit_detail = (
                _parse_budget_overrun_value(circuit_row["value"])
                if circuit_row is not None
                else None
            )
            user_top_row = await store.one(
                "SELECT COALESCE(MAX(total),0) FROM ("
                "SELECT SUM(amount) AS total FROM budget_commitments WHERE day=? GROUP BY subject"
                ")",
                (day,),
            )
            lane_rows = await store.all(
                "SELECT lane, COALESCE(SUM(amount),0) AS total "
                "FROM budget_commitments WHERE day=? "
                "AND lane IN ('patrol','memory','proactive','admin') "
                "GROUP BY lane",
                (day,),
            )
            lane_used = {row["lane"]: row["total"] for row in lane_rows}
            daily_limit = microdollars(store.s.daily_usd)
            monthly_limit = microdollars(getattr(store.s, "monthly_usd", Decimal("40")))
            account_balance = await self._account_balance_unlocked()
            gcp = getattr(store.runtime, "gcp_billing", None)
            manual_set_micro = account_balance["set_microdollars"]
            if gcp is not None:
                try:
                    gcp_summary = gcp.summary_for_budget(manual_set_micro=manual_set_micro)
                except TypeError:
                    gcp_summary = gcp.summary_for_budget()
                gcp_exhausted = self._gcp_hard_stop_exhausted(gcp, manual_set_micro)
            else:
                gcp_summary = None
                gcp_exhausted = False
        return {
            "day_local": day,
            "month_local": day[:7],
            "timezone": store.budget_zone.key,
            "day_utc": day,
            "month_utc": day[:7],
            "daily": daily,
            "daily_observed": daily_observed,
            "daily_calendar_carry": daily_carry,
            "daily_limit": daily_limit,
            "monthly": monthly,
            "monthly_observed": monthly_observed,
            "monthly_calendar_carry": monthly_carry,
            "monthly_limit": monthly_limit,
            "total": total,
            "account_balance": account_balance,
            "gcp_billing": gcp_summary,
            "user_top_daily": user_top_row[0] if user_top_row else 0,
            "user_daily_limit": microdollars(store.s.user_daily_usd),
            "sub_budgets": {
                "patrol": {
                    "used": lane_used.get("patrol", 0),
                    "limit": microdollars(store.s.patrol_daily_usd),
                },
                "memory": {
                    "used": lane_used.get("memory", 0),
                    "limit": microdollars(store.s.memory_daily_usd),
                },
                "proactive": {
                    "used": lane_used.get("proactive", 0),
                    "limit": microdollars(store.s.proactive_daily_usd),
                },
                "admin": {
                    "used": lane_used.get("admin", 0),
                    "limit": microdollars(store.s.admin_daily_usd),
                },
            },
            "hard_stop": circuit
            or daily >= daily_limit
            or monthly >= monthly_limit
            or gcp_exhausted,
            "circuit": circuit,
            "circuit_detail": circuit_detail,
        }

    async def clear_budget_circuit(self) -> dict[str, Any]:
        store = self._store
        async with store.transaction():
            existing = await store.one("SELECT value FROM meta WHERE key='budget_overrun'")
            if existing is not None:
                await store.db.execute("DELETE FROM meta WHERE key='budget_overrun'")
        cleared = existing is not None
        if cleared:
            try:
                await store.runtime.event("budget_circuit_reset", "system")
            except Exception:
                log.warning("event=budget_circuit_reset_audit_failed")
        return {
            "cleared": cleared,
            "budget_status": await self.budget_status(),
        }

    async def lifetime_reconciliation_totals(
        self,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Return (lifetime_usage_row, vertex_paid_usage_row) for billing reconciliation."""
        store = self._store
        async with store.lock:
            usage_row = await store.one(
                "SELECT calls, charged_amount, estimated_amount, estimated_calls "
                "FROM usage_aggregates WHERE period='lifetime'"
            )
            vertex_row = await store.one(
                "SELECT calls, charged_amount, estimated_amount "
                "FROM provider_usage_aggregates WHERE period='lifetime' AND provider='vertex_paid'"
            )
        return (
            dict(usage_row) if usage_row is not None else None,
            dict(vertex_row) if vertex_row is not None else None,
        )
