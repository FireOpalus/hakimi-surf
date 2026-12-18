"""Tests for Gemini 4 cache-write billing, reservation, and SDK version floor."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from google.auth import jwt

from hakimi import gemini as gemini_mod
from hakimi.gcp_billing import (
    MONITORING_SCOPE,
    TOKEN_URI,
    GcpBillingConfig,
    GcpBillingCredentialsUpdate,
    GcpBillingManager,
    _classify_monitoring_token_type,
)
from hakimi.gemini import (
    GEMINI4_CACHE_WRITE_EFFECTIVE_DATE,
    GEMINI4_CACHE_WRITE_MIN_INPUT_TOKENS,
    GEMINI4_CACHE_WRITE_MULTIPLIER,
    CallSpec,
    GeminiGateway,
    _extract_cache_write_tokens,
    _extract_usage_fields,
)
from hakimi.gemini_lease import _BudgetLease
from hakimi.usage_accounting import TokenUsage
from tests.test_gcp_billing_and_monitoring import make_sa_info
from tests.test_sdk_contract import decision_response
from tests.test_sdk_contract import sdk_pair as sdk_pair  # noqa: F401

_PRE_CUTOVER = datetime(2027, 1, 11, 23, 59, 59, tzinfo=UTC)
_AT_CUTOVER = datetime(2027, 1, 12, 0, 0, 0, tzinfo=UTC)
_POST_CUTOVER = datetime(2027, 2, 1, 12, 0, 0, tzinfo=UTC)


def _inter_result(
    *,
    in_tok: int = 10_000,
    out_tok: int = 200,
    thought_tok: int = 100,
    cached_tok: int | None = 0,
    total_tok: int | None = None,
    extra_usage: dict | None = None,
    service_tier: str | None = None,
):
    if total_tok is None:
        total_tok = in_tok + out_tok + thought_tok
    usage_fields = {
        "total_input_tokens": in_tok,
        "total_output_tokens": out_tok,
        "total_thought_tokens": thought_tok,
        "total_cached_tokens": cached_tok,
        "total_tokens": total_tok,
    }
    if extra_usage:
        usage_fields.update(extra_usage)
    return SimpleNamespace(
        id="inter-cw-1",
        status="completed",
        usage=SimpleNamespace(**usage_fields),
        usage_metadata=None,
        service_tier=service_tier,
        steps=[],
    )


def _gc_result(
    *,
    in_tok: int = 10_000,
    out_tok: int = 200,
    thought_tok: int = 100,
    cached_tok: int | None = 0,
    total_tok: int | None = None,
    traffic_type: str | None = None,
    extra_meta: dict | None = None,
    service_tier: str | None = None,
):
    if total_tok is None:
        total_tok = in_tok + out_tok + thought_tok
    meta_fields = {
        "prompt_token_count": in_tok,
        "candidates_token_count": out_tok,
        "thoughts_token_count": thought_tok,
        "cached_content_token_count": cached_tok,
        "total_token_count": total_tok,
        "traffic_type": traffic_type,
    }
    if extra_meta:
        meta_fields.update(extra_meta)
    return SimpleNamespace(
        id="gc-cw-1",
        status="completed",
        usage=None,
        usage_metadata=SimpleNamespace(**meta_fields),
        service_tier=service_tier,
        steps=[],
    )


def _make_spec(**overrides) -> CallSpec:
    async def noop():
        return None

    defaults = {
        "subject": "sub-cw",
        "budget_lane": "chat",
        "model_lane": "hydrogen",
        "input_payload": {"input": "x" * 10_000},
        "output_cap": 1536,
        "deadline_seconds": 15.0,
        "operation": noop,
        "provider": "gemini_paid",
    }
    defaults.update(overrides)
    return CallSpec(**defaults)


# ---------------------------------------------------------------------------
# SDK version floor & wire/usage extraction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_version", ["3.2.0", "3.8.9", "2.9.9"])
def test_gemini_gateway_enforces_sdk_3_9_0_floor(
    settings, store, sdk_pair, monkeypatch, bad_version
):
    monkeypatch.setattr(gemini_mod, "version", lambda _pkg: bad_version)
    with pytest.raises(RuntimeError, match=r"google-genai >= 3\.9\.0 is required"):
        GeminiGateway(
            settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
        )


def test_gemini_gateway_accepts_sdk_3_9_0_and_newer(settings, store, sdk_pair, monkeypatch):
    monkeypatch.setattr(gemini_mod, "version", lambda _pkg: "3.9.0")
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    assert gw.s is settings


def test_token_usage_backward_compat_and_cache_write_validation():
    # Positional 6-arg call remains 100% compatible.
    legacy = TokenUsage(500, 40, 200, 15, "hydrogen", "low")
    assert legacy.cache_write_tokens is None

    valid = TokenUsage(10_000, 200, cached_tokens=8_000, cache_write_tokens=2_000)
    assert valid.cache_write_tokens == 2_000

    valid_zero = TokenUsage(10_000, 200, cached_tokens=8_000, cache_write_tokens=0)
    assert valid_zero.cache_write_tokens == 0

    for bad in (2_001, -1, True, False, 100_000_001, "100"):
        with pytest.raises(ValueError):
            TokenUsage(10_000, 200, cached_tokens=8_000, cache_write_tokens=bad)


def test_extract_usage_fields_stays_5_tuple_and_extracts_cache_write_tokens():
    inter = _inter_result(
        in_tok=10_000,
        out_tok=200,
        thought_tok=100,
        cached_tok=6_000,
        extra_usage={"total_cache_write_tokens": 3_500},
    )
    fields = _extract_usage_fields(inter)
    assert fields == (10_000, 200, 100, 6_000, 10_300)
    assert _extract_cache_write_tokens(inter) == 3_500
    usage = GeminiGateway._usage(inter, "hydrogen", thinking_level="low")
    assert usage is not None
    assert usage.cache_write_tokens == 3_500

    # Explicit 0 must NOT be treated as missing.
    inter_zero = _inter_result(extra_usage={"total_cache_write_tokens": 0})
    assert _extract_cache_write_tokens(inter_zero) == 0
    assert GeminiGateway._usage(inter_zero, "hydrogen").cache_write_tokens == 0

    # GenerateContent usage_metadata alias extraction.
    gc = _gc_result(
        in_tok=8_000,
        cached_tok=2_000,
        extra_meta={"cache_write_token_count": 4_000},
    )
    assert _extract_cache_write_tokens(gc) == 4_000
    assert GeminiGateway._usage(gc, "neon").cache_write_tokens == 4_000

    # Malformed cache_write_tokens (> uncached or bool) is dropped to None safely.
    bad_inter = _inter_result(
        in_tok=10_000, cached_tok=8_000, extra_usage={"total_cache_write_tokens": 2_500}
    )
    assert GeminiGateway._usage(bad_inter, "hydrogen").cache_write_tokens is None
    bool_inter = _inter_result(
        in_tok=10_000, cached_tok=0, extra_usage={"cache_creation_tokens": True}
    )
    assert GeminiGateway._usage(bool_inter, "hydrogen").cache_write_tokens is None


# ---------------------------------------------------------------------------
# UTC cutover date & surcharge helper
# ---------------------------------------------------------------------------


def test_cache_write_effective_date_uses_utc_boundary():
    assert GEMINI4_CACHE_WRITE_EFFECTIVE_DATE == "2027-01-12"
    assert GEMINI4_CACHE_WRITE_MULTIPLIER == Decimal("1.25")
    assert GEMINI4_CACHE_WRITE_MIN_INPUT_TOKENS == 4096

    assert GeminiGateway._cache_write_billing_active(_PRE_CUTOVER) is False
    assert GeminiGateway._cache_write_billing_active(_AT_CUTOVER) is True

    # 2027-01-12 01:00+08:00 is still 2027-01-11 17:00 UTC -> inactive.
    cst = timezone(timedelta(hours=8))
    before_utc = datetime(2027, 1, 12, 1, 0, tzinfo=cst)
    assert GeminiGateway._cache_write_billing_active(before_utc) is False
    # 2027-01-12 08:00+08:00 is 2027-01-12 00:00 UTC -> active.
    at_utc = datetime(2027, 1, 12, 8, 0, tzinfo=cst)
    assert GeminiGateway._cache_write_billing_active(at_utc) is True


# ---------------------------------------------------------------------------
# Pre-cutover vs post-cutover pricing across lanes & service tiers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model_lane,price_mult,expected_base_in,expected_cached_in,expected_out",
    [
        ("hydrogen", Decimal("1"), Decimal("1.50"), Decimal("0.075"), Decimal("7.50")),
        ("helium", Decimal("1"), Decimal("1.50"), Decimal("0.075"), Decimal("7.50")),
        ("neon", Decimal("1"), Decimal("3.00"), Decimal("0.15"), Decimal("15.00")),
        ("carbon", Decimal("1"), Decimal("4.00"), Decimal("0.20"), Decimal("20.00")),
        ("memory_flex", Decimal("1"), Decimal("0.75"), Decimal("0.0375"), Decimal("3.75")),
        ("helium_flex", Decimal("1"), Decimal("0.75"), Decimal("0.0375"), Decimal("3.75")),
        (
            "hydrogen",
            Decimal("1.8"),
            Decimal("2.70"),
            Decimal("0.135"),
            Decimal("13.50"),
        ),
        (
            "helium",
            Decimal("1.8"),
            Decimal("2.70"),
            Decimal("0.135"),
            Decimal("13.50"),
        ),
    ],
)
async def test_pre_vs_post_2027_01_12_pricing_and_reserve_across_lanes(
    settings,
    store,
    sdk_pair,
    model_lane,
    price_mult,
    expected_base_in,
    expected_cached_in,
    expected_out,
):
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    settle_records: list[tuple[Decimal | None, Decimal | None]] = []
    orig_settle = store.settle

    async def spy_settle(reservation, actual, **kwargs):
        settle_records.append((actual, kwargs.get("discounted_actual")))
        return await orig_settle(reservation, actual, **kwargs)

    store.settle = spy_settle
    try:
        in_tok, cached_tok, out_tok, thought_tok = 10_000, 6_000, 200, 100
        uncached_tok = in_tok - cached_tok  # 4,000
        total_out = out_tok + thought_tok  # 300

        provider = "vertex_paid" if price_mult != Decimal("1") else "gemini_paid"
        service_tier = "priority" if price_mult != Decimal("1") else None
        result = (
            _gc_result(
                in_tok=in_tok,
                out_tok=out_tok,
                thought_tok=thought_tok,
                cached_tok=cached_tok,
                traffic_type="ON_DEMAND_PRIORITY",
            )
            if service_tier == "priority"
            else _inter_result(
                in_tok=in_tok,
                out_tok=out_tok,
                thought_tok=thought_tok,
                cached_tok=cached_tok,
            )
        )

        # 1. Pre-2027-01-12: 1.0x uncached input, 0.05x cached read, 1.0x reserve.
        pre_spec = _make_spec(
            model_lane=model_lane,
            provider=provider,
            service_tier=service_tier,
            price_multiplier=price_mult,
            cache_write_enabled=True,
        )
        async with _BudgetLease(gw, pre_spec, priced_at=_PRE_CUTOVER) as pre_lease:
            pre_reserve = pre_lease.reserve_usd
            pre_lease.begin()
            pre_lease.mark_result(result, elapsed=0.1)

        pre_actual, pre_disc = settle_records[-1]
        expected_pre_actual = (in_tok * expected_base_in + total_out * expected_out) / 1_000_000
        expected_pre_disc = (
            uncached_tok * expected_base_in
            + cached_tok * expected_cached_in
            + total_out * expected_out
        ) / 1_000_000
        assert pre_actual == expected_pre_actual
        assert pre_disc == expected_pre_disc
        assert Decimal(0) <= pre_disc <= pre_actual <= pre_reserve

        # 2. On/after 2027-01-12 with cache_write_enabled=True:
        #    1.25x uncached, 0.05x cached, 1.25x reserve.
        post_spec = _make_spec(
            model_lane=model_lane,
            provider=provider,
            service_tier=service_tier,
            price_multiplier=price_mult,
            cache_write_enabled=True,
        )
        async with _BudgetLease(gw, post_spec, priced_at=_AT_CUTOVER) as post_lease:
            post_reserve = post_lease.reserve_usd
            post_lease.begin()
            post_lease.mark_result(result, elapsed=0.1)

        post_actual, post_disc = settle_records[-1]
        write_surcharge = uncached_tok * expected_base_in * Decimal("0.25") / 1_000_000
        expected_post_actual = expected_pre_actual + write_surcharge
        expected_post_disc = (
            uncached_tok * expected_base_in * Decimal("1.25")
            + cached_tok * expected_cached_in
            + total_out * expected_out
        ) / 1_000_000
        assert post_actual == expected_post_actual
        assert post_disc == expected_post_disc
        assert Decimal(0) <= post_disc <= post_actual <= post_reserve
        assert post_reserve > pre_reserve
    finally:
        await gw.close()


async def test_decision_and_embedding_lanes_are_exempt_from_cache_write_surcharge(
    settings, store, sdk_pair
):
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        dec_spec = _make_spec(
            model_lane="decision",
            output_cap=0,
            cache_write_enabled=True,
        )
        async with _BudgetLease(gw, dec_spec, priced_at=_PRE_CUTOVER) as pre_lease:
            pre_reserve = pre_lease.reserve_usd
            pre_lease.begin()
            pre_lease.mark_zero()

        async with _BudgetLease(gw, dec_spec, priced_at=_AT_CUTOVER) as post_lease:
            post_reserve = post_lease.reserve_usd
            post_lease.begin()
            post_lease.mark_result(
                _inter_result(in_tok=10_000, out_tok=0, thought_tok=0, cached_tok=0), elapsed=0.05
            )

        assert post_reserve == pre_reserve
        row = await store.one(
            "SELECT l.status, l.amount FROM ledger l ORDER BY l.rowid DESC LIMIT 1"
        )
        # 10,000 * $0.10 / 1e6 = 1,000 microdollars (1.0x, no 1.25x surcharge).
        assert tuple(row) == ("settled", 1_000)

        emb_result = _inter_result(in_tok=10_000, out_tok=0, thought_tok=0, cached_tok=0)
        emb_usage = GeminiGateway._usage(emb_result, "embedding")
        assert emb_usage is not None
        assert emb_usage.model_lane == "embedding"
        assert GeminiGateway._cache_write_surcharge(
            emb_usage,
            (Decimal("0.15"), Decimal("0")),
            priced_at=_AT_CUTOVER,
            cache_write_enabled=True,
        ) == Decimal(0)

        emb_spec = _make_spec(
            model_lane="embedding",
            output_cap=0,
            cache_write_enabled=True,
        )
        async with _BudgetLease(gw, emb_spec, priced_at=_PRE_CUTOVER) as pre_emb:
            pre_emb_reserve = pre_emb.reserve_usd
            pre_emb.begin()
            pre_emb.mark_zero()

        async with _BudgetLease(gw, emb_spec, priced_at=_AT_CUTOVER) as post_emb:
            assert post_emb.reserve_usd == pre_emb_reserve
            post_emb.begin()
            post_emb.mark_result(emb_result, elapsed=0.05)

        emb_row = await store.one(
            "SELECT l.status, l.amount, u.model_lane FROM ledger l "
            "JOIN ledger_usage u ON u.id=l.id ORDER BY l.rowid DESC LIMIT 1"
        )
        # 10,000 * $0.15 / 1e6 = 1,500 microdollars (1.0x, no 1.25x surcharge).
        assert tuple(emb_row) == ("settled", 1_500, "embedding")
    finally:
        await gw.close()


async def test_vertex_priority_downgrade_to_standard_scales_cache_write_surcharge(
    settings, store, sdk_pair
):
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        spec = _make_spec(
            model_lane="hydrogen",
            provider="vertex_paid",
            service_tier="priority",
            price_multiplier=Decimal("1.8"),
            cache_write_enabled=True,
        )
        async with _BudgetLease(gw, spec, priced_at=_POST_CUTOVER) as lease:
            lease.begin()
            # Vertex reports ON_DEMAND -> downgraded to Standard 1.0x base tier.
            lease.mark_result(
                _gc_result(
                    in_tok=10_000,
                    out_tok=200,
                    thought_tok=100,
                    cached_tok=6_000,
                    traffic_type="ON_DEMAND",
                ),
                elapsed=0.1,
            )

        row = await store.one("SELECT status, amount FROM ledger ORDER BY rowid DESC LIMIT 1")
        # Standard rates: 6000*0.075 + 4000*1.875 + 300*7.50 = 10200 microdollars.
        assert tuple(row) == ("settled", 10_200)
    finally:
        await gw.close()


# ---------------------------------------------------------------------------
# cache_write_enabled=False vs True, 4096 floor, 100% hit, overrun prevention
# ---------------------------------------------------------------------------


async def test_cache_write_disabled_keeps_1x_input_and_reserve_while_preserving_read_discount(
    settings, store, sdk_pair
):
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        spec_off = _make_spec(model_lane="hydrogen", cache_write_enabled=False)
        spec_on = _make_spec(model_lane="hydrogen", cache_write_enabled=True)

        async with _BudgetLease(gw, spec_off, priced_at=_PRE_CUTOVER) as pre_off:
            pre_reserve = pre_off.reserve_usd
            pre_off.begin()
            pre_off.mark_zero()

        async with _BudgetLease(gw, spec_off, priced_at=_AT_CUTOVER) as post_off:
            assert post_off.reserve_usd == pre_reserve
            post_off.begin()
            # 10,000 input (>=4096), 8,000 cached read, 2,000 uncached, 300 out+thought.
            post_off.mark_result(
                _inter_result(in_tok=10_000, out_tok=200, thought_tok=100, cached_tok=8_000),
                elapsed=0.1,
            )

        row_off = await store.one("SELECT status, amount FROM ledger ORDER BY rowid DESC LIMIT 1")
        # 2000*1.50 + 8000*0.075 + 300*7.50 = 5850 microdollars (NO 1.25x surcharge!).
        assert tuple(row_off) == ("settled", 5_850)

        async with _BudgetLease(gw, spec_on, priced_at=_AT_CUTOVER) as post_on:
            assert post_on.reserve_usd > pre_reserve
            post_on.begin()
            post_on.mark_result(
                _inter_result(in_tok=10_000, out_tok=200, thought_tok=100, cached_tok=8_000),
                elapsed=0.1,
            )

        row_on = await store.one("SELECT status, amount FROM ledger ORDER BY rowid DESC LIMIT 1")
        # 2000*1.875 + 8000*0.075 + 300*7.50 = 3750 + 600 + 2250 = 6600 microdollars.
        assert tuple(row_on) == ("settled", 6_600)
    finally:
        await gw.close()


@pytest.mark.parametrize(
    "in_tok,cached_tok,expected_micro",
    [
        # Below 4096 floor -> 1.0x input (no write surcharge).
        (4_095, 0, 6_143),  # ceil(4095 * 1.50) = 6143
        # Exactly 4096 floor, 0 cached -> 1.25x write surcharge on all 4096 tokens.
        (4_096, 0, 7_680),  # 4096 * 1.875 = 7680
        # 100% cache hit -> 0 write surcharge, all 10000 at 0.05x.
        (10_000, 10_000, 750),  # 10000 * 0.075 = 750
        # cached_tokens=None (missing) -> conservative 1.25x on full 10000.
        (10_000, None, 18_750),  # 10000 * 1.875 = 18750
    ],
)
async def test_cache_write_edge_cases_floor_full_hit_and_missing_cached_field(
    settings, store, sdk_pair, in_tok, cached_tok, expected_micro
):
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        spec = _make_spec(model_lane="hydrogen", cache_write_enabled=True)
        async with _BudgetLease(gw, spec, priced_at=_AT_CUTOVER) as lease:
            lease.begin()
            lease.mark_result(
                _inter_result(in_tok=in_tok, out_tok=0, thought_tok=0, cached_tok=cached_tok),
                elapsed=0.1,
            )

        row = await store.one("SELECT status, amount FROM ledger ORDER BY rowid DESC LIMIT 1")
        assert tuple(row) == ("settled", expected_micro)
    finally:
        await gw.close()


async def test_1_25x_reserve_prevents_budget_overrun_circuit_trip_on_large_prompt(
    settings, store, sdk_pair
):
    """A 50k-token 1.25x cache-write prompt must NOT exceed reserve or trip budget_overrun."""
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        # Payload bytes ~ 50,016 -> input_tokens_reserve = 52,064.
        # Old 1.0x reserve (~$0.0896) vs actual 50k*1.875 + 1k*7.5 ($0.10125) would trip circuit.
        spec = _make_spec(
            model_lane="hydrogen",
            input_payload={"input": "a" * 50_000},
            output_cap=1536,
            cache_write_enabled=True,
        )
        async with _BudgetLease(gw, spec, priced_at=_AT_CUTOVER) as lease:
            lease.begin()
            lease.mark_result(
                _inter_result(in_tok=50_000, out_tok=600, thought_tok=400, cached_tok=0),
                elapsed=0.2,
            )

        row = await store.one(
            "SELECT reserved, amount, status FROM ledger ORDER BY rowid DESC LIMIT 1"
        )
        # 50000*1.875 + 1000*7.50 = 93750 + 7500 = 101250 microdollars.
        assert row["status"] == "settled"
        assert row["amount"] == 101_250
        assert row["reserved"] >= row["amount"]
        status = await store.budget_status()
        assert status["circuit"] is False
        events = await store.recent_audit_events(limit=10)
        assert not any(e["code"] == "budget_reservation_minor_overrun" for e in events)
    finally:
        await gw.close()


# ---------------------------------------------------------------------------
# Explicit provider-reported cache_write_tokens vs absent fallback
# ---------------------------------------------------------------------------


async def test_provider_reported_cache_write_tokens_takes_precedence_over_fallback(
    settings, store, sdk_pair
):
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        # 1. Explicit partial cache_write_tokens=1000 of 4000 uncached -> surcharge on 1000 only.
        spec = _make_spec(model_lane="hydrogen", cache_write_enabled=True)
        async with _BudgetLease(gw, spec, priced_at=_AT_CUTOVER) as lease:
            lease.begin()
            lease.mark_result(
                _inter_result(
                    in_tok=10_000,
                    out_tok=0,
                    thought_tok=0,
                    cached_tok=6_000,
                    extra_usage={"total_cache_write_tokens": 1_000},
                ),
                elapsed=0.1,
            )
        row1 = await store.one("SELECT amount FROM ledger ORDER BY rowid DESC LIMIT 1")
        # 6000*0.075 + 3000*1.50 + 1000*1.875 = 450 + 4500 + 1875 = 6825 microdollars.
        assert row1["amount"] == 6_825

        # 2. Explicit cache_write_tokens=0 -> zero surcharge even though input_tokens >= 4096!
        async with _BudgetLease(gw, spec, priced_at=_AT_CUTOVER) as lease:
            lease.begin()
            lease.mark_result(
                _inter_result(
                    in_tok=10_000,
                    out_tok=0,
                    thought_tok=0,
                    cached_tok=6_000,
                    extra_usage={"total_cache_write_tokens": 0},
                ),
                elapsed=0.1,
            )
        row2 = await store.one("SELECT amount FROM ledger ORDER BY rowid DESC LIMIT 1")
        # 6000*0.075 + 4000*1.50 = 450 + 6000 = 6450 microdollars.
        assert row2["amount"] == 6_450
    finally:
        await gw.close()


# ---------------------------------------------------------------------------
# Fallback cost & CallSpec / _call contract
# ---------------------------------------------------------------------------


async def test_fallback_cost_aligns_with_cache_write_enabled_and_stays_bounded(
    settings, store, sdk_pair
):
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        # 1. Timeout / interrupted call (result=None) with >= 4096 estimated input tokens.
        big_payload = {"input": "hello world " * 4_000}
        spec_on = _make_spec(
            model_lane="hydrogen",
            input_payload=big_payload,
            cached_prefix_tokens=2_000,
            cache_write_enabled=True,
        )
        spec_off = _make_spec(
            model_lane="hydrogen",
            input_payload=big_payload,
            cached_prefix_tokens=2_000,
            cache_write_enabled=False,
        )
        async with _BudgetLease(gw, spec_on, priced_at=_AT_CUTOVER) as lease_on:
            fb_on = lease_on.fallback_cost(1.0)
            assert fb_on <= lease_on.reserve_usd
            lease_on.begin()
            lease_on.mark_zero()

        async with _BudgetLease(gw, spec_off, priced_at=_AT_CUTOVER) as lease_off:
            fb_off = lease_off.fallback_cost(1.0)
            assert fb_off <= lease_off.reserve_usd
            lease_off.begin()
            lease_off.mark_zero()

        assert fb_on > fb_off

        # 2. Partial usage (thoughts & total missing -> token_actual=None, usage present).
        partial = SimpleNamespace(
            usage=SimpleNamespace(
                total_input_tokens=10_000,
                total_output_tokens=100,
                total_thought_tokens=None,
                total_cached_tokens=6_000,
                total_tokens=None,
            )
        )
        usage = GeminiGateway._usage(partial, "hydrogen")
        async with _BudgetLease(gw, spec_on, priced_at=_AT_CUTOVER) as lease_p_on:
            fb_p_on = lease_p_on.fallback_cost(1.0, result=partial, usage=usage)
            lease_p_on.begin()
            lease_p_on.mark_zero()

        async with _BudgetLease(gw, spec_off, priced_at=_AT_CUTOVER) as lease_p_off:
            fb_p_off = lease_p_off.fallback_cost(1.0, result=partial, usage=usage)
            lease_p_off.begin()
            lease_p_off.mark_zero()

        # Difference is exactly 4000 * 1.50 * 0.25 / 1e6 = $0.0015.
        assert fb_p_on - fb_p_off == Decimal("0.0015")
    finally:
        await gw.close()


async def test_call_spec_and_gateway_call_forward_cache_write_enabled(
    settings, store, sdk_pair, monkeypatch
):
    # CallSpec defaults to True and forwards cache_write_enabled via keyword_args / dispatch_via.
    default_spec = _make_spec()
    assert default_spec.cache_write_enabled is True
    assert default_spec.keyword_args()["cache_write_enabled"] is True

    seen: list[dict] = []

    async def fake_call(*_args, **kwargs):
        seen.append(kwargs)
        return "ok"

    off_spec = _make_spec(cache_write_enabled=False)
    assert await off_spec.dispatch_via(fake_call) == "ok"
    assert seen[-1]["cache_write_enabled"] is False

    # End-to-end gw._call(..., cache_write_enabled=False vs True) on 2027-01-12.
    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    monkeypatch.setattr(gw, "_pricing_now", lambda: _AT_CUTOVER)
    try:

        async def return_usage():
            return _inter_result(in_tok=10_000, out_tok=0, thought_tok=0, cached_tok=0)

        await gw._call(
            "sub-call",
            "chat",
            "hydrogen",
            {"input": "a" * 10_000},
            256,
            10.0,
            return_usage,
            cache_write_enabled=False,
        )
        await gw._call(
            "sub-call",
            "chat",
            "hydrogen",
            {"input": "a" * 10_000},
            256,
            10.0,
            return_usage,
            cache_write_enabled=True,
        )

        rows = await store.all("SELECT reserved, amount FROM ledger ORDER BY rowid")
        assert len(rows) == 2
        assert rows[0]["amount"] == 15_000  # 10k * 1.50
        assert rows[1]["amount"] == 18_750  # 10k * 1.875
        assert rows[1]["reserved"] > rows[0]["reserved"]
        assert rows[1]["reserved"] >= rows[1]["amount"]
    finally:
        await gw.close()


# ---------------------------------------------------------------------------
# Cloud Monitoring token-type bucketing (gcp_billing.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label,expected",
    [
        ("input", "input_tokens"),
        ("prompt", "input_tokens"),
        ("output", "output_tokens"),
        ("candidates", "output_tokens"),
        ("thought", "thought_tokens"),
        ("reasoning", "thought_tokens"),
        ("cached", "cached_tokens"),
        ("cached_content", "cached_tokens"),
        ("cache_read", "cached_tokens"),
        ("cached_input", "cached_tokens"),
        ("cache-read", "cached_tokens"),
        ("cache_write", "cache_write_tokens"),
        ("cache-write", "cache_write_tokens"),
        ("cache_creation", "cache_write_tokens"),
        ("cache_creation_input_tokens", "cache_write_tokens"),
        ("cached_content_write", "cache_write_tokens"),
        ("implicit_cache_write_tokens", "cache_write_tokens"),
        ("", None),
        ("unknown_metric", None),
    ],
)
def test_monitoring_token_type_classifier_separates_cache_write_from_cache_read(label, expected):
    assert _classify_monitoring_token_type(label) == expected


async def test_gcp_monitoring_sync_tracks_cache_write_without_polluting_cache_read_or_total(store):
    sa = make_sa_info(project_id="mon-cw-proj")
    v_rid = await store.reserve("u1", "chat", Decimal("0.10"), provider="vertex_paid")
    await store.settle(
        v_rid,
        Decimal("0.02"),
        usage=TokenUsage(
            10_000,
            200,
            cached_tokens=6_000,
            thought_tokens=50,
            model_lane="hydrogen",
            cache_write_tokens=4_000,
        ),
    )

    series = [
        {
            "metric": {"labels": {"type": "input"}},
            "resource": {"labels": {"model_user_id": "gemini-4-hydrogen"}},
            "points": [{"value": {"int64Value": "10000"}}],
        },
        {
            "metric": {"labels": {"type": "output"}},
            "resource": {"labels": {"model_user_id": "gemini-4-hydrogen"}},
            "points": [{"value": {"int64Value": "200"}}],
        },
        {
            "metric": {"labels": {"type": "thought"}},
            "resource": {"labels": {"model_user_id": "gemini-4-hydrogen"}},
            "points": [{"value": {"int64Value": "50"}}],
        },
        {
            "metric": {"labels": {"type": "cache_read"}},
            "resource": {"labels": {"model_user_id": "gemini-4-hydrogen"}},
            "points": [{"value": {"int64Value": "6000"}}],
        },
        {
            "metric": {"labels": {"type": "cache_write"}},
            "resource": {"labels": {"model_user_id": "gemini-4-hydrogen"}},
            "points": [{"value": {"int64Value": "3000"}}],
        },
        {
            "metric": {"labels": {"type": "cache_creation"}},
            "resource": {"labels": {"model_user_id": "gemini-4-hydrogen"}},
            "points": [{"value": {"int64Value": "1000"}}],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URI:
            assertion = parse_qs(request.content.decode())["assertion"][0]
            claims = jwt.decode(assertion, verify=False)
            assert claims["scope"] == MONITORING_SCOPE
            return httpx.Response(200, json={"access_token": "mon-tok", "expires_in": 3600})
        return httpx.Response(200, json={"timeSeries": series})

    mgr = GcpBillingManager(store, transport=httpx.MockTransport(handler))
    await mgr.initialize()
    await mgr.update_credentials(
        GcpBillingCredentialsUpdate(gcp_service_account_json=json.dumps(sa))
    )
    await mgr.set_config(
        GcpBillingConfig(monitoring_enabled=True, monitoring_project="mon-cw-proj")
    )

    st = await mgr.sync_monitoring()
    mon = st["monitoring"]
    assert mon["status"] == "in_sync"
    assert mon["delta_tokens"] == 0
    assert mon["official"]["input_tokens"] == 10_000
    assert mon["official"]["output_tokens"] == 200
    assert mon["official"]["thought_tokens"] == 50
    assert mon["official"]["cached_tokens"] == 6_000
    assert mon["official"]["cache_write_tokens"] == 4_000
    assert mon["official"]["total_tokens"] == 10_250
    assert mon["official"]["by_model"][0]["cached_tokens"] == 6_000
    assert mon["official"]["by_model"][0]["cache_write_tokens"] == 4_000
    assert mon["official"]["by_model"][0]["total_tokens"] == 10_250
