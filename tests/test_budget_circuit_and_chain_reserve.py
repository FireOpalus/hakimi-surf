"""Regression tests for stateful-chain token reservation and budget circuit breaker recovery."""

from __future__ import annotations

import base64
from decimal import Decimal

import httpx
import pytest

from hakimi.gemini import GeminiGateway
from hakimi.media import ModelImage
from hakimi.security import Rejected
from hakimi.service import Service
from tests.fakes import FakeBili
from tests.test_admin import admin_api as admin_api  # noqa: F401
from tests.test_group_context_chain_v114 import group
from tests.test_sdk_contract import decision_response, interaction_response
from tests.test_sdk_contract import sdk_pair as sdk_pair  # noqa: F401
from tests.test_streaming_v0100 import ActionSender, action

_TINY_PNG = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
    b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")


async def test_minor_reservation_drift_settles_without_latching_circuit(store):
    """Sub-0.5-cent / <=5% estimation drift charges full actual cost without hard-stopping."""
    # Reproduces the real 2026-12-06 incident: reserved $0.072023 vs actual $0.072510 (+$0.000487).
    res = await store.reserve("u1", "chat", Decimal("0.072023"), model_lane="hydrogen")
    await store.settle(res, Decimal("0.072510"), model_lane="hydrogen")

    status = await store.budget_status()
    assert status["circuit"] is False
    assert status["circuit_detail"] is None
    assert status["hard_stop"] is False
    assert status["daily"] == 72_510

    # Subsequent calls continue working normally.
    nxt = await store.reserve("u1", "chat", Decimal("0.01"))
    await store.settle(nxt, Decimal("0.005"))

    events = await store.recent_audit_events(limit=10)
    assert any(e["code"] == "budget_reservation_minor_overrun" for e in events)


async def test_material_overrun_and_zero_reserve_still_latch_circuit_with_detail(store):
    """Material overruns (>5% or >$0.005) and zero-reserve paid calls still latch circuit."""
    # Case 1: Large reservation ($0.20) exceeded by $0.006 (> $0.005 cap) -> latches!
    res = await store.reserve("u1", "chat", Decimal("0.20"), model_lane="hydrogen")
    with pytest.raises(Rejected, match="budget_reservation_exceeded"):
        await store.settle(res, Decimal("0.206"), model_lane="hydrogen")

    status = await store.budget_status()
    assert status["circuit"] is True
    assert status["hard_stop"] is True
    assert status["circuit_detail"] is not None
    assert status["circuit_detail"]["reserved"] == 200_000
    assert status["circuit_detail"]["amount"] == 206_000
    assert status["circuit_detail"]["overrun"] == 6_000
    assert status["circuit_detail"]["lane"] == "chat"
    assert status["circuit_detail"]["model_lane"] == "hydrogen"

    with pytest.raises(Rejected, match="budget_circuit_open"):
        await store.reserve("u2", "chat", Decimal("0.01"))

    # Case 2: Clear circuit restores reservations and logs audit event.
    cleared = await store.clear_budget_circuit()
    assert cleared["cleared"] is True
    assert cleared["budget_status"]["circuit"] is False
    assert cleared["budget_status"]["circuit_detail"] is None
    assert cleared["budget_status"]["hard_stop"] is False
    # Calling clear again is an idempotent no-op.
    cleared_again = await store.clear_budget_circuit()
    assert cleared_again["cleared"] is False

    # Case 3: Zero-reserved paid call ALWAYS latches circuit even for 1 microdollar.
    zres = await store.reserve("u1", "chat", Decimal("0"), model_lane="hydrogen")
    with pytest.raises(Rejected, match="budget_reservation_exceeded"):
        await store.settle(zres, Decimal("0.000001"), model_lane="hydrogen")
    assert (await store.budget_status())["circuit"] is True


async def test_legacy_circuit_flag_string_1_and_admin_reset_endpoint(admin_api):  # noqa: F811
    """Admin DELETE /admin/api/budget/circuit clears both legacy '1' and JSON circuit markers."""
    app, client, _ = admin_api
    store = app.state.service.store
    await store.db.execute("INSERT OR REPLACE INTO meta VALUES ('budget_overrun', '1')")
    await store.db.commit()

    ov_before = (await client.get("/admin/api/global/overview")).json()
    assert ov_before["budget_circuit_open"] is True
    assert ov_before["budget_status"]["circuit"] is True
    assert ov_before["budget_status"]["circuit_detail"] == {}

    reset_resp = await client.delete("/admin/api/budget/circuit")
    assert reset_resp.status_code == 200
    body = reset_resp.json()
    assert body["cleared"] is True
    assert body["budget_status"]["circuit"] is False
    assert body["budget_status"]["hard_stop"] is False

    ov_after = (await client.get("/admin/api/global/overview")).json()
    assert ov_after["budget_circuit_open"] is False
    assert ov_after["budget_status"]["circuit"] is False

    events = await store.recent_audit_events(limit=10)
    assert any(e["code"] == "budget_circuit_reset" for e in events)


async def test_continuation_chain_carries_server_tokens_into_next_turn_reserve(
    settings,
    store,
    message,
    sdk_pair,  # noqa: F811
):
    """When Turn 1 carries heavy media/context on a stateful chain, Turn 2 plain text
    must reserve at least the server's accumulated chain tokens instead of dropping back
    to local text-only history size."""
    turn_idx = 0

    def handler(request):
        nonlocal turn_idx
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        turn_idx += 1
        resp = interaction_response()
        if turn_idx == 1:
            # Turn 1 carries an image (+8192 reserve); server bills 19,500 input tokens
            # (within Turn 1 reserve, well above plain-text-only byte_count + 2048).
            resp["id"] = "inter_img_1"
            resp["steps"] = [
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": action(bubbles=["看到图啦~"])}],
                }
            ]
            resp["usage"] = {
                "total_input_tokens": 19_500,
                "total_output_tokens": 289,
                "total_thought_tokens": 284,
                "total_tokens": 20_073,
            }
            return httpx.Response(200, json=resp)
        # Turn 2 sends 4-char plain text continuation without a new image; Google's stateful
        # chain retains Turn 1's image + reply -> actual input grows to 22,800 tokens!
        resp["id"] = "inter_txt_2"
        resp["steps"] = [
            {
                "type": "model_output",
                "content": [{"type": "text", "text": action(bubbles=["确实不止这一个~"])}],
            }
        ]
        resp["usage"] = {
            "total_input_tokens": 22_800,
            "total_output_tokens": 242,
            "total_thought_tokens": 173,
            "total_cached_tokens": 5_610,
            "total_tokens": 23_215,
        }
        return httpx.Response(200, json=resp)

    gate = GeminiGateway(settings, store, *sdk_pair(handler))
    sender = ActionSender()
    svc = Service(settings, store, gate, FakeBili(), sender)
    settings.group_policies = {"onebot:40000": "at_only"}

    m1 = group(message, event_id="2001", addressed=True, text="[图片]")
    snap1 = await svc.sessions.snapshot(m1)
    trace1: dict = {}
    img = ModelImage(mime_type="image/png", data=_TINY_PNG, resolution="high")
    await gate.generate(
        {
            "current_message": "[图片]",
            "recent_messages": snap1["recent_messages"],
            "session_epoch": snap1["epoch"],
            "history_revision": snap1["history_revision"],
            "interaction_chains": snap1["interaction_chains"],
        },
        "subj-chain",
        message=m1,
        images=[img],
        generation_trace=trace1,
    )
    commit1 = trace1["chain_commit"]
    assert commit1["chain_tokens"] == 20_073
    assert commit1["chain_media_tokens"] == settings.image_token_reserve

    assert await svc.sessions.commit_chain(
        m1,
        lane=commit1["lane"],
        interaction_id=commit1["interaction_id"],
        expected_epoch=commit1["epoch"],
        trim_version=commit1["trim_version"],
        system_digest=commit1["system_digest"],
        covered_seq=commit1["covered_seq"],
        turns=commit1["turns"],
        context_digests=commit1["context_digests"],
        seen_nearby=commit1["seen_nearby"],
        chain_tokens=commit1["chain_tokens"],
        chain_media_tokens=commit1["chain_media_tokens"],
    )

    # Turn 2: 4-char plain text continuation without new image!
    m2 = group(message, event_id="2002", addressed=True, text="并非唯一")
    snap2 = await svc.sessions.snapshot(m2)
    assert snap2["interaction_chains"]["hydrogen"]["chain_tokens"] == 20_073
    trace2: dict = {}
    await gate.generate(
        {
            "current_message": "并非唯一",
            "recent_messages": snap2["recent_messages"],
            "session_epoch": snap2["epoch"],
            "history_revision": snap2["history_revision"],
            "interaction_chains": snap2["interaction_chains"],
        },
        "subj-chain",
        message=m2,
        generation_trace=trace2,
    )

    rows = await store.all(
        "SELECT l.reserved, l.amount, l.status FROM ledger l "
        "JOIN ledger_usage u ON u.id=l.id "
        "WHERE l.lane='chat' AND u.model_lane='hydrogen' ORDER BY l.rowid"
    )
    assert len(rows) == 2
    assert rows[1]["status"] == "settled"
    assert rows[1]["reserved"] > rows[1]["amount"]
    assert (await store.budget_status())["circuit"] is False
    events = await store.recent_audit_events(limit=10)
    assert not any(e["code"] == "budget_reservation_minor_overrun" for e in events)
    assert trace2["chain_commit"]["chain_tokens"] == 23_215
    await svc.stop()
