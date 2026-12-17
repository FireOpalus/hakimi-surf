"""Call specification, attempt diagnostics, and unified budget lease for `GeminiGateway`."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from .context_budget import estimate_tokens
from .gemini_wire import (
    GEMINI4_CACHE_WRITE_MIN_INPUT_TOKENS,
    GEMINI4_CACHE_WRITE_MULTIPLIER,
)
from .provider_diagnostics import MAX_ATTEMPTS
from .security import Rejected
from .store import DigestReviewCredit
from .streaming import StreamProgress
from .usage_accounting import TokenUsage
from .work_usage import model_work


@dataclass
class CallSpec:
    """Typed specification for a single leased model call executed by `GeminiGateway`."""

    subject: str
    budget_lane: str
    model_lane: str
    input_payload: Any
    output_cap: int
    deadline_seconds: float
    operation: Callable[[], Awaitable[Any]]
    image_tokens: int = 0
    work_kind: str | None = None
    digest_review: DigestReviewCredit | None = None
    before_call: Any = None
    context_limit: int | None = None
    stream_retryable: bool = False
    additional_reserve: Decimal = Decimal(0)
    additional_actual: Callable[[Any], Decimal | None] | None = None
    fallback_media_tokens: int | None = None
    fallback_additional: Decimal | None = None
    cached_prefix_tokens: int = 0
    stream_progress: StreamProgress | None = None
    call_state: dict[str, bool] | None = None
    thinking_level: str | None = None
    price_override: tuple[Decimal, Decimal] | None = None
    price_multiplier: Decimal = Decimal(1)
    provider: str = "gemini_paid"
    service_tier: str | None = None
    audit_stage: str = "generation"
    attempts: list[dict] | None = None
    free_fallback_eligible: bool = False
    vertex_fallback_eligible: bool = False
    chain_input_floor: int = 0
    cache_write_enabled: bool = True

    def keyword_args(self) -> dict[str, Any]:
        """Build keyword arguments matching `GeminiGateway._call` for transparent forwarding."""
        kwargs: dict[str, Any] = {
            "image_tokens": self.image_tokens,
            "work_kind": self.work_kind,
            "before_call": self.before_call,
            "context_limit": self.context_limit,
            "stream_retryable": self.stream_retryable,
            "additional_reserve": self.additional_reserve,
            "additional_actual": self.additional_actual,
            "fallback_media_tokens": self.fallback_media_tokens,
            "fallback_additional": self.fallback_additional,
            "cached_prefix_tokens": self.cached_prefix_tokens,
            "stream_progress": self.stream_progress,
            "call_state": self.call_state,
            "thinking_level": self.thinking_level,
            "price_override": self.price_override,
            "price_multiplier": self.price_multiplier,
            "provider": self.provider,
            "service_tier": self.service_tier,
            "audit_stage": self.audit_stage,
            "attempts": self.attempts,
            "free_fallback_eligible": self.free_fallback_eligible,
            "vertex_fallback_eligible": self.vertex_fallback_eligible,
            "cache_write_enabled": self.cache_write_enabled,
        }
        if self.digest_review is not None:
            kwargs["digest_review"] = self.digest_review
        if self.chain_input_floor > 0:
            kwargs["chain_input_floor"] = self.chain_input_floor
        return kwargs

    async def dispatch_via(self, call_fn: Callable[..., Awaitable[Any]]) -> Any:
        """Invoke a `GeminiGateway._call`-compatible callable preserving positional arg order."""
        return await call_fn(
            self.subject,
            self.budget_lane,
            self.model_lane,
            self.input_payload,
            self.output_cap,
            self.deadline_seconds,
            self.operation,
            **self.keyword_args(),
        )


@dataclass
class _CallOutcome:
    """Classified outcome of a leased provider operation prior to post-settlement actions."""

    kind: Literal["success", "timeout", "error"]
    result: Any = None
    http_status: int | None = None
    non_billable: bool = False
    stream_started: bool = False


class _AttemptRecorder:
    """Bounded per-call attempt diagnostics accumulator."""

    def __init__(self, spec: CallSpec) -> None:
        self.spec = spec
        self.attempts: list[dict] = spec.attempts if spec.attempts is not None else []

    def observe(self, facts: dict[str, Any], elapsed: float) -> None:
        spec = self.spec
        entry: dict[str, Any] = {
            "stage": spec.audit_stage,
            "provider": spec.provider,
            "model_lane": spec.model_lane,
            "timeout_ms": round(spec.deadline_seconds * 1000),
            "elapsed_ms": round(elapsed * 1000),
            **facts,
        }
        if spec.service_tier in {"standard", "priority"}:
            entry["service_tier"] = spec.service_tier
        if spec.stream_progress is not None:
            entry["stream_phase"] = (
                "partial_output"
                if spec.stream_progress.output_text
                else "started"
                if spec.stream_progress.started
                else "waiting"
            )
        self.attempts.append(entry)
        del self.attempts[:-MAX_ATTEMPTS]

    def snapshot(self) -> list[dict]:
        return list(self.attempts)

    def rejected(self, code: str, detail: str = "") -> Rejected:
        exc = Rejected(code, detail)
        exc.provider_diagnostics = self.snapshot()
        return exc


class _BudgetLease:
    """Single-point reservation and settlement context manager for a gateway model call.

    Invariants:
    - Reserves budget on ``__aenter__``; if reservation fails, ``__aexit__`` is never entered.
    - Invokes ``store.settle`` at most once across all exit paths (normal, error, cancel).
    - Uses ``asyncio.shield`` when committing settlement so cancellation cannot leak an
      unsettled reservation.
    """

    def __init__(
        self,
        gateway: Any,
        spec: CallSpec,
        *,
        serialized: str | None = None,
        byte_count: int | None = None,
        priced_at: datetime | None = None,
    ) -> None:
        self.gateway = gateway
        self.spec = spec
        if serialized is None:
            serialized = json.dumps(spec.input_payload, ensure_ascii=False)
        self.serialized = serialized
        self.byte_count = len(serialized.encode("utf-8")) if byte_count is None else byte_count
        self._fixed_priced_at: datetime | None = priced_at
        self.priced_at: datetime = priced_at or datetime.now(UTC)
        self.base_rates: tuple[Decimal, Decimal] = (Decimal(0), Decimal(0))
        self.effective_multiplier: Decimal = Decimal(1)
        self.rates: tuple[Decimal, Decimal] = (Decimal(0), Decimal(0))
        self.reserve_usd: Decimal = Decimal(0)
        self.reservation: str | None = None
        self.started_at: float | None = None
        self._settled: bool = False
        self._mode: Literal["unset", "zero", "fallback", "result"] = "unset"
        self._result: Any = None
        self._elapsed: float | None = None

    @property
    def settled(self) -> bool:
        return self._settled

    async def __aenter__(self) -> _BudgetLease:
        spec = self.spec
        self.priced_at = (
            self._fixed_priced_at
            if self._fixed_priced_at is not None
            else self.gateway._pricing_now()
            if hasattr(self.gateway, "_pricing_now")
            else datetime.now(UTC)
        )
        self.base_rates = (
            spec.price_override
            if spec.price_override is not None
            else self.gateway._price(spec.model_lane, at=self.priced_at)
        )
        self.effective_multiplier = (
            spec.price_multiplier if spec.price_multiplier > 0 else Decimal(1)
        )
        self.rates = (
            self.base_rates[0] * self.effective_multiplier,
            self.base_rates[1] * self.effective_multiplier,
        )
        base_input_tokens = self.byte_count + 2048
        input_tokens_reserve = (
            max(base_input_tokens, spec.chain_input_floor)
            if spec.chain_input_floor > 0
            else base_input_tokens
        )
        reserve_input_rate = self.rates[0]
        if (
            spec.cache_write_enabled
            and self.gateway._is_cache_write_billable_lane(spec.model_lane)
            and self.gateway._cache_write_billing_active(self.priced_at)
        ):
            reserve_input_rate = self.rates[0] * GEMINI4_CACHE_WRITE_MULTIPLIER
        self.reserve_usd = (
            (input_tokens_reserve + spec.image_tokens) * reserve_input_rate
            + spec.output_cap * self.rates[1]
        ) / 1_000_000 + spec.additional_reserve

        with model_work(spec.work_kind or spec.budget_lane + "." + spec.model_lane):
            self.reservation = await self.gateway.store.reserve(
                spec.subject,
                spec.budget_lane,
                self.reserve_usd,
                **self.gateway._reserve_kwargs(spec.model_lane, spec.thinking_level, spec.provider),
                **({"digest_review": spec.digest_review} if spec.digest_review is not None else {}),
            )
        return self

    def begin(self) -> float:
        """Mark the moment the provider operation begins executing."""
        self.started_at = time.monotonic()
        return self.started_at

    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        return max(0.0, time.monotonic() - self.started_at)

    def mark_zero(self) -> None:
        """Record a non-billable zero-charge settlement."""
        self._mode = "zero"
        self._result = None
        self._elapsed = 0.0

    def mark_fallback(self, elapsed: float | None = None) -> None:
        """Record an uncertain/interrupted call requiring bounded fallback settlement."""
        self._mode = "fallback"
        self._result = None
        self._elapsed = self.elapsed() if elapsed is None else max(0.0, elapsed)

    def mark_result(self, result: Any, elapsed: float | None = None) -> None:
        """Record a completed provider result for actual-usage settlement."""
        self._mode = "result"
        self._result = result
        self._elapsed = self.elapsed() if elapsed is None else max(0.0, elapsed)

    def _operation_not_dispatched(self) -> bool:
        spec = self.spec
        return (spec.stream_progress is not None and not spec.stream_progress.dispatched) or (
            spec.call_state is not None and not spec.call_state.get("dispatched", True)
        )

    def fallback_cost(
        self,
        elapsed: float,
        *,
        result: Any = None,
        usage: TokenUsage | None = None,
        token_actual: Decimal | None = None,
        settle_rates: tuple[Decimal, Decimal] | None = None,
        settle_multiplier: Decimal | None = None,
    ) -> Decimal:
        """Estimate bounded fallback cost when exact provider usage is unavailable."""
        spec = self.spec
        active_rates = settle_rates or self.rates
        active_mult = (
            settle_multiplier if settle_multiplier is not None else self.effective_multiplier
        )
        extra = (
            spec.additional_reserve
            if spec.fallback_additional is None
            else spec.fallback_additional
        )
        if result is not None and token_actual is not None:
            disc = self.gateway._discounted(
                token_actual,
                usage,
                active_rates,
                priced_at=self.priced_at,
                price_multiplier=active_mult,
            )
            est = (disc if disc is not None else token_actual) + extra
        elif result is not None and usage is not None:
            est_out = usage.output_tokens + min(spec.output_cap, 256)
            gross = (usage.input_tokens * active_rates[0] + est_out * active_rates[1]) / 1_000_000
            gross += self.gateway._cache_write_surcharge(
                usage,
                active_rates,
                priced_at=self.priced_at,
                cache_write_enabled=spec.cache_write_enabled,
            )
            disc = self.gateway._discounted(
                gross,
                usage,
                active_rates,
                priced_at=self.priced_at,
                price_multiplier=active_mult,
            )
            est = (disc if disc is not None else gross) + extra
        else:
            media = (
                spec.image_tokens
                if spec.fallback_media_tokens is None
                else spec.fallback_media_tokens
            )
            in_tokens = estimate_tokens(self.serialized) + 256 + media
            cached_rate = self.gateway._cached_input_rate(spec.model_lane, priced_at=self.priced_at)
            effective_cached_rate = cached_rate * active_mult if cached_rate is not None else None
            cached_in = (
                min(in_tokens, max(0, spec.cached_prefix_tokens))
                if (
                    effective_cached_rate is not None
                    and Decimal(0) <= effective_cached_rate <= active_rates[0]
                )
                else 0
            )
            uncached_in_rate = active_rates[0]
            if (
                spec.cache_write_enabled
                and in_tokens >= GEMINI4_CACHE_WRITE_MIN_INPUT_TOKENS
                and self.gateway._is_cache_write_billable_lane(spec.model_lane)
                and self.gateway._cache_write_billing_active(self.priced_at)
            ):
                uncached_in_rate = active_rates[0] * GEMINI4_CACHE_WRITE_MULTIPLIER
            in_cost = (in_tokens - cached_in) * uncached_in_rate + cached_in * (
                effective_cached_rate or Decimal(0)
            )
            if spec.output_cap <= 0:
                out_tokens = 0
            elif spec.stream_progress is not None:
                streamed = estimate_tokens(spec.stream_progress.output_text)
                out_tokens = min(
                    spec.output_cap,
                    streamed + min(512, max(64, math.ceil(elapsed * 90))),
                )
            else:
                out_tokens = min(spec.output_cap, min(768, max(128, math.ceil(elapsed * 90))))
            est = (in_cost + out_tokens * active_rates[1]) / 1_000_000 + extra
        floor = Decimal("0.000001") if self.reserve_usd > 0 else Decimal(0)
        return min(self.reserve_usd, max(floor, est))

    def _build_settlement_payload(
        self, exc_type: type[BaseException] | None
    ) -> tuple[Decimal | None, dict[str, Any], bool]:
        spec = self.spec
        base_meta: dict[str, Any] = {
            "model_lane": spec.model_lane,
            "thinking_level": spec.thinking_level,
            "provider": spec.provider,
        }
        use_zero = self._mode == "zero" or (
            self._mode == "unset"
            and (
                self.started_at is None
                or (exc_type is asyncio.CancelledError and self._operation_not_dispatched())
            )
        )
        if use_zero:
            return Decimal(0), {"discounted_actual": Decimal(0), **base_meta}, False

        if self._mode == "result":
            result = self._result
            elapsed = self._elapsed if self._elapsed is not None else self.elapsed()
            settle_multiplier = self.effective_multiplier
            settle_rates = self.rates
            if (
                spec.provider == "vertex_paid"
                and spec.service_tier == "priority"
                and self.effective_multiplier != Decimal(1)
                and self.gateway._vertex_downgraded_to_standard(result)
            ):
                settle_multiplier = Decimal(1)
                settle_rates = self.base_rates
            token_actual = self.gateway._actual(result, settle_rates)
            usage = self.gateway._usage(result, spec.model_lane, thinking_level=spec.thinking_level)
            if token_actual is not None:
                token_actual = token_actual + self.gateway._cache_write_surcharge(
                    usage,
                    settle_rates,
                    priced_at=self.priced_at,
                    cache_write_enabled=spec.cache_write_enabled,
                )
            actual = token_actual
            if spec.additional_actual is not None:
                extra = spec.additional_actual(result)
                actual = (
                    token_actual + extra if token_actual is not None and extra is not None else None
                )
            discounted = self.gateway._discounted(
                actual,
                usage,
                settle_rates,
                priced_at=self.priced_at,
                price_multiplier=settle_multiplier,
            )
            fallback = (
                self.fallback_cost(
                    elapsed,
                    result=result,
                    usage=usage,
                    token_actual=token_actual,
                    settle_rates=settle_rates,
                    settle_multiplier=settle_multiplier,
                )
                if actual is None
                else None
            )
            return (
                actual,
                {
                    "usage": usage,
                    "discounted_actual": discounted,
                    "fallback_actual": fallback,
                    **base_meta,
                },
                spec.digest_review is not None,
            )

        elapsed = self._elapsed if self._elapsed is not None else self.elapsed()
        return None, {"fallback_actual": self.fallback_cost(elapsed), **base_meta}, False

    async def _commit_settle(self, exc_type: type[BaseException] | None) -> None:
        if self._settled or self.reservation is None:
            return
        self._settled = True
        actual, kwargs, suppress_digest_overrun = self._build_settlement_payload(exc_type)
        try:
            await asyncio.shield(
                self.gateway.store.settle(
                    self.reservation,
                    actual,
                    **self.gateway._settle_kwargs(**kwargs),
                )
            )
        except Rejected as exc:
            if not suppress_digest_overrun or str(exc) != "budget_reservation_exceeded":
                raise

    async def settle_now(self) -> None:
        """Explicitly commit settlement once; subsequent ``__aexit__`` becomes a no-op."""
        await self._commit_settle(None)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> Literal[False]:
        await self._commit_settle(exc_type)
        return False
