"""Targeted unit tests for P0-5 `_BudgetLease`, `CallSpec`, `GenerateRequest`, and helpers."""

from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from hakimi.gemini import CallSpec, GeminiGateway, GenerateRequest
from hakimi.gemini_cascade import (
    ProviderCascadeExecutor,
    build_chain_commit,
    resolve_chain_wire_payload,
)
from hakimi.gemini_generate import SchemaRetryGuard, _prepare_generation
from hakimi.gemini_lease import _AttemptRecorder, _BudgetLease
from hakimi.gemini_stream import StreamConsumer
from hakimi.generation_policy import GenerationPlan, Scenario
from hakimi.outbound_actions import CHAT_RESPONSE_FORMAT
from hakimi.provider_diagnostics import MAX_ATTEMPTS
from hakimi.routing import RouteDecision
from hakimi.security import Rejected
from hakimi.store import DigestReviewCredit
from hakimi.streaming import StreamProgress
from tests.test_sdk_contract import decision_response, interaction_response
from tests.test_sdk_contract import sdk_pair as sdk_pair


def _usage_ns(
    *,
    in_tok: int = 100,
    out_tok: int = 20,
    thought_tok: int = 30,
    cached_tok: int = 80,
    total_tok: int = 150,
    service_tier: str | None = None,
    traffic_type: str | None = None,
):
    if traffic_type is not None:
        return SimpleNamespace(
            id="gc-1",
            status="completed",
            usage=None,
            usage_metadata=SimpleNamespace(
                prompt_token_count=in_tok,
                candidates_token_count=out_tok,
                thoughts_token_count=thought_tok,
                cached_content_token_count=cached_tok,
                total_token_count=total_tok,
                traffic_type=traffic_type,
            ),
            service_tier=service_tier,
            steps=[],
        )
    return SimpleNamespace(
        id="inter-1",
        status="completed",
        usage=SimpleNamespace(
            total_input_tokens=in_tok,
            total_output_tokens=out_tok,
            total_thought_tokens=thought_tok,
            total_cached_tokens=cached_tok,
            total_tokens=total_tok,
        ),
        usage_metadata=None,
        service_tier=service_tier,
        steps=[],
    )


def _dummy_spec(**overrides) -> CallSpec:
    async def noop():
        return None

    defaults = {
        "subject": "sub-1",
        "budget_lane": "chat",
        "model_lane": "hydrogen",
        "input_payload": {"input": "hello"},
        "output_cap": 256,
        "deadline_seconds": 15.0,
        "operation": noop,
        "provider": "gemini_paid",
    }
    defaults.update(overrides)
    return CallSpec(**defaults)


# ---------------------------------------------------------------------------
# _BudgetLease tests
# ---------------------------------------------------------------------------


async def test_budget_lease_normal_settle_and_no_double_settle(settings, store, sdk_pair):
    import httpx

    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    settle_calls: list[tuple[str, Decimal | None, dict]] = []
    orig_settle = store.settle

    async def spy_settle(reservation, actual, **kwargs):
        settle_calls.append((reservation, actual, kwargs))
        return await orig_settle(reservation, actual, **kwargs)

    store.settle = spy_settle
    try:
        spec = _dummy_spec(thinking_level="low", provider="gemini_paid")
        async with _BudgetLease(gw, spec) as lease:
            assert lease.reservation is not None
            assert not lease.settled
            lease.begin()
            lease.mark_result(_usage_ns(), elapsed=0.25)
            await lease.settle_now()
            assert lease.settled
            # Explicit duplicate settle_now() + __aexit__ must both be strict no-ops.
            await lease.settle_now()

        assert len(settle_calls) == 1
        row = await store.one(
            "SELECT l.status, l.amount, u.estimated_amount, p.provider "
            "FROM ledger l JOIN ledger_usage u ON u.id=l.id JOIN ledger_provider p ON p.id=l.id"
        )
        # (20*1.50 + 80*0.075 + 50*7.50) / 1e6 = 411 microdollars
        assert tuple(row) == ("settled", 411, 411, "gemini_paid")
    finally:
        await gw.close()


async def test_budget_lease_zero_charge_before_begin_and_on_unhandled_exception(
    settings, store, sdk_pair
):
    import httpx

    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        # 1. Failure before lease.begin() (e.g. post-reserve guard) settles $0.
        with pytest.raises(Rejected, match="guard_failed"):
            async with _BudgetLease(gw, _dummy_spec()) as lease:
                assert lease.reservation is not None
                raise Rejected("guard_failed")

        # 2. Unhandled exception after lease.begin() without mark_* settles bounded fallback
        #    and NEVER leaks an open reservation.
        with pytest.raises(RuntimeError, match="unexpected_boom"):
            async with _BudgetLease(gw, _dummy_spec()) as lease:
                lease.begin()
                raise RuntimeError("unexpected_boom")

        rows = await store.all("SELECT status, amount FROM ledger ORDER BY rowid")
        assert len(rows) == 2
        assert tuple(rows[0]) == ("settled", 0)
        assert rows[1]["status"] == "unknown" and rows[1]["amount"] > 0
        open_count = (await store.one("SELECT COUNT(*) FROM ledger WHERE status='reserved'"))[0]
        assert open_count == 0
    finally:
        await gw.close()


async def test_budget_lease_cancellation_not_dispatched_vs_dispatched_and_shielded_settle(
    settings, store, sdk_pair
):
    import httpx

    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        # 1. CancelledError when call_state["dispatched"] is False -> $0 settlement.
        with pytest.raises(asyncio.CancelledError):
            async with _BudgetLease(gw, _dummy_spec(call_state={"dispatched": False})) as lease:
                lease.begin()
                raise asyncio.CancelledError

        # 2. CancelledError when dispatched -> bounded fallback settlement.
        with pytest.raises(asyncio.CancelledError):
            async with _BudgetLease(gw, _dummy_spec(call_state={"dispatched": True})) as lease:
                lease.begin()
                raise asyncio.CancelledError

        # 3. Task cancelled mid-store.settle(): asyncio.shield must let settlement commit!
        entered_settle = asyncio.Event()
        release_settle = asyncio.Event()
        orig_settle = store.settle
        settle_invocations = 0

        async def slow_settle(*args, **kwargs):
            nonlocal settle_invocations
            settle_invocations += 1
            entered_settle.set()
            await release_settle.wait()
            return await orig_settle(*args, **kwargs)

        store.settle = slow_settle

        async def worker():
            async with _BudgetLease(gw, _dummy_spec()) as lease:
                lease.begin()
                lease.mark_zero()

        task = asyncio.create_task(worker())
        await asyncio.wait_for(entered_settle.wait(), timeout=2.0)
        task.cancel()
        release_settle.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Give shielded inner coroutine a tick to finish committing.
        await asyncio.sleep(0.05)

        assert settle_invocations == 1
        rows = await store.all("SELECT status, amount FROM ledger ORDER BY rowid")
        assert len(rows) == 3
        assert tuple(rows[0]) == ("settled", 0)
        assert rows[1]["status"] == "unknown" and rows[1]["amount"] > 0
        assert tuple(rows[2]) == ("settled", 0)
    finally:
        await gw.close()


@pytest.mark.parametrize("emitted_output", [False, True])
async def test_call_zero_charge_on_zero_output_sse_429_vs_partial_output(
    settings, store, sdk_pair, emitted_output
):
    import httpx

    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        progress = StreamProgress()
        progress.dispatched = True
        progress.started = True
        progress.error_code = "rate_limit_exceeded"
        if emitted_output:
            await progress.emit_text("{")

        async def fail_sse():
            raise Rejected("stream_provider_error")

        with pytest.raises(Rejected, match="stream_provider_error") as exc_info:
            await gw._call(
                "sub-sse",
                "chat",
                "hydrogen",
                {"input": "hi"},
                256,
                10.0,
                fail_sse,
                stream_progress=progress,
                provider="vertex_paid",
                service_tier="standard",
            )

        [diag] = exc_info.value.provider_diagnostics
        assert diag["service_tier"] == "standard"
        assert diag["stream_phase"] == ("partial_output" if emitted_output else "started")
        row = await store.one("SELECT status, amount FROM ledger ORDER BY rowid DESC LIMIT 1")
        if emitted_output:
            assert row["status"] == "unknown" and row["amount"] > 0
        else:
            assert tuple(row) == ("settled", 0)
    finally:
        await gw.close()


@pytest.mark.parametrize(
    "traffic_type,expected_micro",
    [("ON_DEMAND_PRIORITY", 740), ("ON_DEMAND", 411)],
)
async def test_budget_lease_vertex_priority_passthrough_and_standard_downgrade(
    settings, store, sdk_pair, traffic_type, expected_micro
):
    import httpx

    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        spec = _dummy_spec(
            provider="vertex_paid",
            service_tier="priority",
            price_multiplier=Decimal("1.8"),
        )
        async with _BudgetLease(gw, spec) as lease:
            lease.begin()
            lease.mark_result(_usage_ns(traffic_type=traffic_type), elapsed=0.1)

        row = await store.one(
            "SELECT l.status, l.amount, p.provider "
            "FROM ledger l JOIN ledger_provider p ON p.id=l.id ORDER BY l.rowid DESC LIMIT 1"
        )
        assert tuple(row) == ("settled", expected_micro, "vertex_paid")
    finally:
        await gw.close()


async def test_budget_lease_digest_review_overrun_suppression(settings, store, sdk_pair):
    import httpx

    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    try:
        orig_settle = store.settle

        async def overrun_settle(*args, **kwargs):
            await orig_settle(*args, **kwargs)
            raise Rejected("budget_reservation_exceeded")

        store.settle = overrun_settle

        # Without digest_review -> propagates Rejected("budget_reservation_exceeded").
        with pytest.raises(Rejected, match="budget_reservation_exceeded"):
            async with _BudgetLease(gw, _dummy_spec()) as lease:
                lease.begin()
                lease.mark_result(_usage_ns(), elapsed=0.1)

        # With digest_review -> suppresses budget_reservation_exceeded.
        credit = DigestReviewCredit("rev-1", Decimal("0.01"))
        async with _BudgetLease(
            gw, _dummy_spec(budget_lane="proactive", digest_review=credit)
        ) as lease:
            lease.begin()
            lease.mark_result(_usage_ns(), elapsed=0.1)
        await store.release_digest_review(credit)
    finally:
        await gw.close()


async def test_call_spec_dispatch_via_preserves_positional_args_for_spies():
    seen: list[tuple[tuple, dict]] = []

    async def fake_call(*args, **kwargs):
        seen.append((args, kwargs))
        return "ok"

    spec = _dummy_spec(model_lane="neon", service_tier="priority", provider="vertex_paid")
    assert await spec.dispatch_via(fake_call) == "ok"
    [(args, kwargs)] = seen
    assert len(args) == 7
    assert args[0] == "sub-1"
    assert args[1] == "chat"
    assert args[2] == "neon"
    assert kwargs["service_tier"] == "priority"
    assert kwargs["provider"] == "vertex_paid"
    assert "digest_review" not in kwargs


# ---------------------------------------------------------------------------
# _AttemptRecorder, StreamConsumer, SchemaRetryGuard, Chain helpers tests
# ---------------------------------------------------------------------------


def test_attempt_recorder_caps_entries_and_records_phase_and_service_tier():
    progress = StreamProgress()
    spec = _dummy_spec(
        provider="vertex_paid",
        service_tier="priority",
        stream_progress=progress,
        deadline_seconds=12.5,
    )
    recorder = _AttemptRecorder(spec)
    for idx in range(MAX_ATTEMPTS + 3):
        recorder.observe({"cause": "http", "http_status": 500 + (idx % 3)}, 0.1 * idx)
    assert len(recorder.attempts) == MAX_ATTEMPTS
    assert recorder.attempts[-1]["service_tier"] == "priority"
    assert recorder.attempts[-1]["stream_phase"] == "waiting"
    assert recorder.attempts[-1]["timeout_ms"] == 12500

    progress.started = True
    recorder.observe({"cause": "stream_error"}, 0.5)
    assert recorder.attempts[-1]["stream_phase"] == "started"

    progress.text_parts.append("hello")
    recorder.observe({"cause": "stream_error"}, 0.7)
    exc = recorder.rejected("gemini_unavailable", "rate_limited")
    assert exc.detail == "rate_limited"
    assert exc.provider_diagnostics[-1]["stream_phase"] == "partial_output"


async def test_stream_consumer_normalize_and_stream_cleanup():
    closed = False

    class FakeStream:
        def __init__(self, chunks, fail_after: int | None = None):
            self._chunks = chunks
            self._fail_after = fail_after
            self._idx = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._fail_after is not None and self._idx >= self._fail_after:
                raise RuntimeError("boom")
            if self._idx >= len(self._chunks):
                raise StopAsyncIteration
            item = self._chunks[self._idx]
            self._idx += 1
            return item

        async def aclose(self):
            nonlocal closed
            closed = True

    chunks = [
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            SimpleNamespace(thought=True, text="internal"),
                            SimpleNamespace(thought=False, text="你好"),
                        ]
                    ),
                    finish_reason=None,
                )
            ],
            usage_metadata=None,
            service_tier="standard",
        ),
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[SimpleNamespace(thought=False, text="喵")]),
                    finish_reason="STOP",
                )
            ],
            usage_metadata=SimpleNamespace(prompt_token_count=10),
            service_tier=None,
        ),
    ]
    emitted: list[str] = []
    progress = StreamProgress(on_text=emitted.append)
    res = await StreamConsumer.consume_generate_content_stream(FakeStream(chunks), progress)
    assert closed is True
    assert progress.started is True and progress.thought_steps == 1
    assert emitted == ["你好", "喵"]
    assert res.status == "completed"
    assert res.service_tier == "standard"
    assert res.steps[0].content[0].text == "你好喵"

    # Error mid-stream still closes stream cleanly.
    closed = False
    with pytest.raises(RuntimeError, match="boom"):
        await StreamConsumer.consume_generate_content_stream(FakeStream(chunks, fail_after=1))
    assert closed is True

    # Safety block & forbidden action rejections.
    with pytest.raises(Rejected, match="content_blocked"):
        StreamConsumer.normalize_generate_content(
            [SimpleNamespace(candidates=[], prompt_feedback=SimpleNamespace(block_reason="SAFETY"))]
        )
    with pytest.raises(Rejected, match="unexpected_model_action"):
        StreamConsumer.normalize_generate_content(
            [
                SimpleNamespace(
                    candidates=[
                        SimpleNamespace(
                            content=SimpleNamespace(
                                parts=[SimpleNamespace(thought=False, function_call={"name": "x"})]
                            ),
                            finish_reason="STOP",
                        )
                    ]
                )
            ]
        )


def test_schema_retry_guard_resolution_and_output_validation(settings, store, message, sdk_pair):
    import httpx

    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    req = GenerateRequest(payload={"current_message": "hi"}, subject="s", message=message)
    prepared = _prepare_generation(gw, req)
    assert prepared.active_response_schema == CHAT_RESPONSE_FORMAT

    # Invalid JSON for chat -> Rejected("invalid_action_output").
    bad_res = SimpleNamespace(
        status="completed",
        steps=[
            SimpleNamespace(
                type="model_output", content=[SimpleNamespace(type="text", text="not-json")]
            )
        ],
    )
    with pytest.raises(Rejected, match="invalid_action_output"):
        SchemaRetryGuard.validate_output(prepared, bad_res)

    # Abstain chat clears voice_text / sing_song and skips output screen.
    abstain_json = json.dumps(
        {
            "abstain": True,
            "bubbles": ["ignored"],
            "anchor": {"reply_id": "m1"},
            "sticker": {"label": "happy"},
            "image_digest": None,
            "voice_text": "should_clear",
            "sing_song": "should_clear",
        }
    )
    abstain_res = SimpleNamespace(
        status="completed",
        steps=[
            SimpleNamespace(
                type="model_output", content=[SimpleNamespace(type="text", text=abstain_json)]
            )
        ],
    )
    validated = SchemaRetryGuard.validate_output(prepared, abstain_res)
    assert validated.abstained_chat is True
    assert validated.skip_output_screen is True
    parsed = json.loads(validated.text)
    assert parsed["bubbles"] == [""]
    assert parsed["voice_text"] is None and parsed["sing_song"] is None

    # Search turn only skips output screen and marks search_turn_only=True.
    search_json = json.dumps(
        {
            "abstain": False,
            "bubbles": [""],
            "anchor": {},
            "sticker": {},
            "image_digest": None,
            "search_query": "最新天气",
        }
    )
    search_res = SimpleNamespace(
        status="completed",
        steps=[
            SimpleNamespace(
                type="model_output", content=[SimpleNamespace(type="text", text=search_json)]
            )
        ],
    )
    validated_search = SchemaRetryGuard.validate_output(prepared, search_res)
    assert validated_search.search_turn_only is True
    assert validated_search.skip_output_screen is True


def test_continuation_chain_wire_resolution_and_commit_helper(settings, store, message, sdk_pair):
    import httpx

    gw = GeminiGateway(
        settings, store, *sdk_pair(lambda _: httpx.Response(200, json=decision_response()))
    )
    rows = [
        {
            "seq": 1,
            "role": "user",
            "user_id": message.user_id,
            "text": "旧话题",
            "created_at": 1700000000.0,
        },
        {
            "seq": 2,
            "role": "user",
            "user_id": message.user_id,
            "text": "新话题",
            "created_at": 1700000100.0,
        },
    ]
    req = GenerateRequest(
        payload={
            "current_message": "继续聊",
            "recent_messages": rows,
            "session_epoch": 3,
            "history_revision": 2,
        },
        subject="sub",
        message=message,
    )
    prepared = _prepare_generation(gw, req)
    digest = store.vault.digest("static-prefix", prepared.system)
    req.payload["interaction_chains"] = {
        "hydrogen": {
            "interaction_id": "inter-prev",
            "expires": time.time() + 1800,
            "epoch": 3,
            "trim_version": 2,
            "system_digest": digest,
            "covered_seq": 1,
            "turns": 2,
        }
    }
    plan = GenerationPlan("low", 1024, "hydrogen")

    # Valid continuation uses delta rows and computes full-history reserve_data.
    wire = resolve_chain_wire_payload(
        gw,
        prepared,
        plan,
        rows,
        active_system_digest=digest,
        allow_chain=True,
        developer_fallback=False,
        force_no_chain=False,
        try_interactions=True,
    )
    assert wire.prev_id == "inter-prev"
    assert wire.turns == 3
    assert "旧话题" not in wire.wire_data and "新话题" in wire.wire_data
    assert "旧话题" in wire.reserve_data and "新话题" in wire.reserve_data

    # developer_fallback=True drops chain and rebuilds full local history.
    wire_fb = resolve_chain_wire_payload(
        gw,
        prepared,
        plan,
        rows,
        active_system_digest=digest,
        allow_chain=True,
        developer_fallback=True,
        force_no_chain=False,
        try_interactions=True,
    )
    assert wire_fb.prev_id is None and wire_fb.turns == 1
    assert "旧话题" in wire_fb.wire_data

    executor = ProviderCascadeExecutor(gw, prepared)
    executor.used_rows = rows
    executor.used_turns = 3
    executor.used_wire_state = {"context_digests": {"summary": "abc"}, "seen_nearby": ["e1"]}
    commit = build_chain_commit(prepared, executor, SimpleNamespace(id="inter-next"))
    assert commit == {
        "lane": "hydrogen",
        "interaction_id": "inter-next",
        "epoch": 3,
        "trim_version": 2,
        "system_digest": digest,
        "covered_seq": 2,
        "turns": 3,
        "context_digests": {"summary": "abc"},
        "seen_nearby": ["e1"],
    }


async def test_generate_request_preserves_store_false_for_sandbox_and_background(
    settings, store, message, sdk_pair
):
    import httpx

    seen_bodies: list[dict] = []

    def handler(request):
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(200, json=interaction_response())

    gw = GeminiGateway(settings, store, *sdk_pair(handler))
    try:
        # Sandbox chat -> store=False
        await gw.generate(
            {"current_message": "sandbox-hi"},
            "sub-sb",
            message=message,
            route=RouteDecision(tier=1, sandbox_mode=True),
        )
        # Background task (DAILY_DIARY) -> store=False
        await gw.generate(
            {"public_data": "diary"},
            "sub-bg",
            scenario=Scenario.DAILY_DIARY,
            budget_lane="proactive",
        )
        # Normal owner chat -> store=True
        await gw.generate({"current_message": "normal-hi"}, "sub-ok", message=message)

        assert [b["store"] for b in seen_bodies] == [False, False, True]
    finally:
        await gw.close()
