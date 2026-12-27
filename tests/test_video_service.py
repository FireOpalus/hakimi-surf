"""Video job deadlines stay separate from ordinary chat replay windows."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from hakimi.gemini import GeminiGateway
from hakimi.modules.adapters import Sender
from hakimi.modules.onebot_transport import WebSocketTransport
from hakimi.routing import RouteDecision
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi.store import Store
from hakimi.video_policy import VideoWatchConfig
from tests.fakes import call_guard
from tests.test_crossborder_transport import Peer, response, ws_settings
from tests.test_sdk_contract import decision_response, interaction_response
from tests.test_sdk_contract import sdk_pair as sdk_pair
from tests.test_service import run_message
from tests.test_service import service as service
from tests.test_service import videos as videos
from tests.test_service_turn_refactor import _action_json


@pytest.mark.parametrize("video_request", [False, True])
async def test_only_validated_video_jobs_get_a_bounded_longer_reply_deadline(
    service, message, videos, video_request
):
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    current = message.model_copy(update={"text": videos[0].url if video_request else "你好"})
    job = await run_message(service, current)
    persisted = await service.store.one("SELECT expires FROM jobs WHERE id=?", (job["id"],))
    reply = await service.store.one("SELECT expires FROM outbox WHERE id=?", (job["id"],))
    seconds = 900 if video_request else service.s.event_ttl_seconds
    assert (
        persisted["expires"] == reply["expires"] == job["expires"] == message.created_at + seconds
    )
    assert not await service.store.all("SELECT * FROM video_watch_attempts")


@pytest.mark.parametrize(
    ("resolved_after", "batch_ttl", "stored_ttl", "allowed"),
    [
        (29.9, 30, 30, True),
        (30, 30, 30, False),
        (32, 30, 30, False),
        (29, 28, 30, False),
        (29, 30, 28, False),
    ],
)
async def test_short_link_must_resolve_before_both_video_extension_deadlines(
    service, message, videos, monkeypatch, resolved_after, batch_ttl, stored_ttl, allowed
):
    service.s.event_ttl_seconds = 30
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    start = now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    current = message.model_copy(
        update={"text": "看看这个短链", "short_urls": ["https://b23.tv/test"]}
    )
    assert await service.accept(current) == "accepted"
    now = start + 27
    job = await service.store.claim()
    # A batch can expire before its leading job. The row can also expire during lookup.
    job["expires"] = start + batch_ttl

    async def resolve_short(url):
        nonlocal now
        if stored_ttl < 30:
            async with service.store.transaction():
                await service.store.db.execute(
                    "UPDATE jobs SET expires=? WHERE id=?", (start + stored_ttl, job["id"])
                )
        now = start + resolved_after
        return videos[0].bvid

    service.bili.resolve_short = resolve_short
    await service.process(job)
    assert now == start + resolved_after
    row = await service.store.one("SELECT status,expires FROM jobs WHERE id=?", (job["id"],))
    if allowed:
        assert row["status"] == "done"
        assert row["expires"] == job["expires"] == start + 900
        now = start + 250
        assert await service.deliver_once()
        assert len(service.sender.sent) == 1
    else:
        assert row["status"] == "cancelled"
        assert row["expires"] == start + stored_ttl
        assert job["expires"] == start + batch_ttl
        assert not service.bili.calls
        assert [call[0] for call in service.ai.calls] == ["screen"]
        assert not await service.store.one("SELECT 1 FROM outbox")


@pytest.mark.parametrize(
    ("enabled", "video_request", "elapsed", "expected"),
    [
        (True, True, 250, "sent"),
        (True, True, 901, "expired"),
        (True, False, 250, "expired"),
        (False, True, 250, "expired"),
    ],
)
async def test_delivery_honors_only_validated_video_extension(
    service, message, videos, monkeypatch, enabled, video_request, elapsed, expected
):
    await service.video_watch.set_config(VideoWatchConfig(enabled=enabled, daily_limit=0))
    current = message.model_copy(update={"text": videos[0].url if video_request else "你好"})
    job = await run_message(service, current)
    monkeypatch.setattr(time, "time", lambda: message.created_at + elapsed)
    await service.deliver_once()
    row = await service.store.one("SELECT status FROM outbox WHERE id=?", (job["id"],))
    assert row["status"] == expected
    assert [m.created_at for m, _, _ in service.sender.sent] == (
        [message.created_at] if expected == "sent" else []
    )


@pytest.mark.sqlite_durable
@pytest.mark.parametrize(
    ("route", "old_ttl", "new_ttl", "clock_skew"),
    [
        ("chat", 240, 30, 0),
        ("disabled_video", 240, 30, -10),
        ("video", 240, 30, 10),
        ("video", 30, 240, 0),
    ],
)
async def test_restored_pending_message_cannot_outlive_either_chat_ttl(
    service, message, videos, monkeypatch, route, old_ttl, new_ttl, clock_skew
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    service.s.event_ttl_seconds = old_ttl
    await service.video_watch.set_config(VideoWatchConfig(enabled=route == "video", daily_limit=0))
    current = message.model_copy(
        update={
            "text": "你好" if route == "chat" else videos[0].bvid,
            "created_at": now + clock_skew,
        }
    )
    assert await service.accept(current) == "accepted"
    await service.store.close()

    deadline = min(now, current.created_at) + min(old_ttl, new_ttl)
    now = deadline + 1
    restored = Store(service.s.model_copy(update={"event_ttl_seconds": new_ttl}))
    await restored.open()
    try:
        assert await restored.claim() is None
        row = await restored.one(
            "SELECT status,expires,payload FROM jobs WHERE id=?", (restored.event_key(current),)
        )
        assert tuple(row) == ("expired", deadline, None)
        assert not service.ai.calls and not service.bili.calls
    finally:
        await restored.close()


@pytest.mark.sqlite_durable
@pytest.mark.parametrize(
    ("route", "first_skew", "second_skew", "expected_deadline"),
    [
        ("chat", 0, None, 30),
        ("disabled_video", 10, None, 30),
        ("chat", 0, -9, 21),
        ("video", 10, None, 900),
        ("video", 0, -9, 891),
    ],
)
async def test_longer_ttl_after_restart_preserves_the_claimed_reply_window(
    service, message, videos, monkeypatch, route, first_skew, second_skew, expected_deadline
):
    start = now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    service.s.event_ttl_seconds = 30
    service.s.group_debounce_seconds = 1.0
    service.s.group_debounce_max_seconds = 2.0
    first = message.model_copy(
        update={
            "text": "你好" if route == "chat" else videos[0].url,
            "created_at": start + first_skew,
        }
    )
    assert await service.store.admit(first) == "accepted"
    if second_skew is not None:
        second = first.model_copy(
            update={"event_id": "more", "text": "补充", "created_at": start + second_skew}
        )
        assert await service.store.admit(second) == "accepted"
    await service.store.close()

    now = start + 10
    settings = service.s.model_copy(update={"event_ttl_seconds": 240})
    restored = Store(settings)
    await restored.open()
    try:
        wire = SimpleNamespace(call=AsyncMock(return_value={"message_id": 123}))
        async with httpx.AsyncClient() as http:
            fresh = Service(
                settings, restored, service.ai, service.bili, Sender(settings, http, wire)
            )
            fresh.bili_watcher.public_material = fresh.bili.material
            await fresh.video_watch.set_config(
                VideoWatchConfig(enabled=route == "video", daily_limit=0)
            )
            job = await restored.claim()
            assert job["expires"] == start + (21 if second_skew is not None else 30)
            if second_skew is not None:
                assert len(job["batch_messages"]) == 2
            await fresh.process(job)
            now = start + (250 if route == "video" else expected_deadline + 1)
            await fresh.deliver_once()
        row = await restored.one("SELECT status,expires FROM outbox WHERE id=?", (job["id"],))
        assert row["expires"] == job["expires"] == start + expected_deadline
        assert row["status"] == ("sent" if route == "video" else "expired")
        assert wire.call.await_count == int(route == "video")
    finally:
        await restored.close()


@pytest.mark.sqlite_durable
async def test_restored_legacy_outbox_cannot_block_the_next_message(service, message, monkeypatch):
    start = now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    service.s.event_ttl_seconds = 30
    job = await run_message(service, message)
    async with service.store.transaction():
        # An older version re-expanded ordinary pending replies to the new TTL.
        await service.store.db.execute(
            "UPDATE outbox SET expires=? WHERE id=?", (start + 240, job["id"])
        )
    await service.store.close()
    now = start + 31
    restored = Store(service.s.model_copy(update={"event_ttl_seconds": 240}))
    await restored.open()
    try:
        followup = message.model_copy(update={"event_id": "followup", "created_at": now})
        assert await restored.admit(followup) == "accepted"
        assert (await restored.claim())["id"] == restored.event_key(followup)
        assert await restored.claim_reply() is None
        row = await restored.one("SELECT status,expires FROM outbox WHERE id=?", (job["id"],))
        assert tuple(row) == ("expired", start + 30)
    finally:
        await restored.close()


@pytest.mark.sqlite_durable
@pytest.mark.parametrize("route", ["chat", "disabled_video", "video"])
async def test_restored_reply_obeys_shorter_chat_ttl_except_for_video(
    service, message, videos, monkeypatch, route
):
    await service.video_watch.set_config(VideoWatchConfig(enabled=route == "video", daily_limit=0))
    current = message.model_copy(update={"text": "你好" if route == "chat" else videos[0].url})
    job = await run_message(service, current)
    await service.store.close()
    settings = service.s.model_copy(update={"event_ttl_seconds": 30})
    restored = Store(settings)
    await restored.open()
    try:
        monkeypatch.setattr(time, "time", lambda: message.created_at + 60)
        wire = SimpleNamespace(call=AsyncMock(return_value={"message_id": 123}))
        async with httpx.AsyncClient() as http:
            sender = Sender(settings, http, wire)
            fresh = Service(settings, restored, service.ai, service.bili, sender)
            await fresh.deliver_once()
        row = await restored.one("SELECT status FROM outbox WHERE id=?", (job["id"],))
        if route == "video":
            assert row["status"] == "sent"
            assert wire.call.await_count == 1
            assert wire.call.await_args.args[0] == "send_private_msg"
        else:
            wire.call.assert_not_awaited()
            assert row["status"] in {"expired", "cancelled"}
    finally:
        await restored.close()


@pytest.mark.parametrize(
    "phase", ["context", "shortlink", "lookup", "withdrawn_command", "withdrawn_chat"]
)
async def test_early_video_followup_merges_before_analysis(
    service, message, videos, monkeypatch, phase
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    service.ai.intent = RouteDecision("chat", tier=1)
    current = message.model_copy(
        update={
            "text": "看看刚才那个视频" if phase == "lookup" else "帮我看看这个短链",
            "short_urls": [] if phase == "lookup" else ["https://b23.tv/test"],
            "user_id": "30000",
            "conversation_id": "30000",
        }
    )
    entered, resume = asyncio.Event(), asyncio.Event()
    gather_context = service._phase_gather_context
    original_generate = service.ai.generate

    async def context(ctx):
        if phase != "shortlink" and not entered.is_set():
            entered.set()
            await resume.wait()
        await gather_context(ctx)

    async def resolve_short(url):
        assert url == current.short_urls[0]
        if phase == "shortlink" and not entered.is_set():
            entered.set()
            await asyncio.Event().wait()  # The follow-up should interrupt this lookup.
        return videos[0].bvid

    async def generate(payload, subject, **kwargs):
        if kwargs.get("summary"):
            return await original_generate(payload, subject, **kwargs)
        await call_guard(kwargs)
        if payload.get("bili_watch_status") == "done":
            return _action_json(bubbles=["看完了喵"])
        return _action_json(
            bubbles=[""], bili_lookup={"mode": "watch_video", "query": videos[0].bvid}
        )

    service._phase_gather_context = context
    service.bili.resolve_short = resolve_short
    service.ai.generate = generate
    assert await service.accept(current) == "accepted"
    job = await service.store.claim()
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.process(job))
        await entered.wait()
        now += 2
        if phase.startswith("withdrawn_"):
            withdrawn = message.model_copy(
                update={
                    "event_id": "withdrawn",
                    "user_id": current.user_id,
                    "conversation_id": current.conversation_id,
                    "text": "/help" if phase == "withdrawn_command" else "我说错了",
                    "created_at": now,
                }
            )
            assert await service.accept(withdrawn) == "accepted"
            async with service.store.transaction():
                await service.store.db.execute(
                    "INSERT INTO message_recalls VALUES (?,?)",
                    (service.store.event_key(withdrawn), now),
                )
        followup = current.model_copy(
            update={"event_id": "more", "text": "重点讲后半段", "short_urls": [], "created_at": now}
        )
        assert await service.accept(followup) == "accepted"
        resume.set()

    assert not service.bili.calls
    assert not await service.store.claim_reply()
    combined = await service.store.claim()
    assert combined["id"] == job["id"]
    assert combined["expires"] == message.created_at + service.s.event_ttl_seconds
    assert [m["text"] for m in combined["batch_messages"]] == [current.text, followup.text]
    assert combined["payload"]["short_urls"] == current.short_urls
    await service.process(combined)
    now += 250
    await service.deliver_once()
    assert service.bili.calls == [videos[0].bvid]
    assert [m.event_id for m, _, _ in service.sender.sent] == [current.event_id]
    assert await service.store.claim() is None


@pytest.mark.parametrize(
    "phase", ["fits", "before_watch", "during_requeue", "after_requeue", "with_previews"]
)
async def test_video_requeue_respects_the_real_decision_input_limit(
    service, message, videos, monkeypatch, sdk_pair, phase
):
    # Each message fits the real gate independently. Adding the escaped batch
    # records can cross the decision token limit well below the debounce byte cap.
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    store = service.store
    generations = []

    def handler(request):
        if request.url.path.endswith("decisions"):
            return httpx.Response(200, json=decision_response())
        generations.append(request.url.path)
        return httpx.Response(200, json=interaction_response())

    gate = GeminiGateway(service.s, store, *sdk_pair(handler))
    service.ai.screen = gate.screen
    service.ai.generate = gate.generate
    if phase == "after_requeue":
        service.s.group_debounce_seconds = 1
        service.s.group_debounce_max_seconds = 3

    async def send(mid, segment):
        assert (
            await service.accept_event(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": message.bot_id,
                    "user_id": "30000",
                    "group_id": "40000",
                    "message_id": mid,
                    "time": now,
                    "message": [{"type": "at", "data": {"qq": message.bot_id}}, segment],
                }
            )
            == "accepted"
        )

    repeats = {"fits": 200, "with_previews": 235}.get(phase, 275)
    if phase == "with_previews":
        service.enrich = AsyncMock(
            return_value=[{"title": "春" * 120, "description": "山" * 160}] * 2
        )

    async def resolve_forward(action, params):
        assert action == "get_forward_msg"
        nodes = [{"message": "参考材料" * repeats} for _ in range(4)]
        if phase == "with_previews":
            nodes[0]["message"] += " https://example.org https://example.net"
        return {"messages": nodes}

    monkeypatch.setattr(service.context_resolver, "_rpc", resolve_forward)
    await send("11", {"type": "text", "data": {"text": videos[0].bvid}})
    now += 4
    job = await store.claim()
    forward = {"type": "forward", "data": {"id": "101"}}
    delayed = phase in {"during_requeue", "after_requeue"}
    if delayed:
        await send("12", {"type": "text", "data": {"text": "重点看后半段"}})
    else:
        await send("13", forward)
    if phase == "during_requeue":
        original_requeue = store.groups.requeue_interrupted

        async def requeue(interrupted):
            await send("13", forward)
            await original_requeue(interrupted)

        monkeypatch.setattr(store.groups, "requeue_interrupted", requeue)
    await service.process(job)
    if phase == "after_requeue":
        await send("13", forward)
    if delayed or phase == "fits":
        assert not service.bili.calls
        now += 4
        merged = await store.claim()
        assert [m["event_id"] for m in merged["batch_messages"]] == [
            "11",
            "12" if delayed else "13",
        ]
        await service.process(merged)
    assert await service.deliver_once()
    if phase != "fits":
        separate = await store.claim()
        assert separate["payload"]["event_id"] == "13"
        assert separate["payload"]["text"].count("参考材料") == repeats * 4
        await service.process(separate)
        assert await service.deliver_once()
    assert service.bili.calls == [videos[0].bvid]
    assert [m.event_id for m, _, _ in service.sender.sent] == (
        ["11"] if phase == "fits" else ["11", "13"]
    )
    assert len(generations) == len(service.sender.sent)
    assert not await store.one("SELECT 1 FROM jobs WHERE status<>'done'")


@pytest.mark.parametrize("after_interrupt", [False, True])
async def test_large_forward_stays_separate_from_video_requeue(
    service, message, videos, monkeypatch, after_interrupt
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    service.s.group_debounce_seconds = 1
    service.s.group_debounce_max_seconds = 3
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    store = service.store
    video = message.model_copy(update={"event_id": "11", "text": videos[0].bvid})
    assert await service.accept(video) == "accepted"
    now += 4
    job = await store.claim()
    forward = video.model_copy(
        update={"event_id": "13", "text": "[合并转发]", "forward_ids": ["101", "102"]}
    )

    async def resolve_forward(action, params):
        assert action == "get_forward_msg"
        return {"messages": [{"message": "参考材料 " * 400}] * 7}

    monkeypatch.setattr(service.context_resolver, "_rpc", resolve_forward)
    if after_interrupt:
        followup = video.model_copy(update={"event_id": "12", "text": "看看后半段"})
        assert await service.accept(followup) == "accepted"
        requeue = store.groups.requeue_interrupted

        async def requeue_after_forward(interrupted):
            assert await service.accept(forward) == "accepted"
            await requeue(interrupted)

        monkeypatch.setattr(store.groups, "requeue_interrupted", requeue_after_forward)
    else:
        assert await service.accept(forward) == "accepted"
    await service.process(job)
    if after_interrupt:
        assert not service.bili.calls
        combined = await store.claim()
        assert [m["event_id"] for m in combined["batch_messages"]] == ["11", "12"]
        await service.process(combined)
    assert service.bili.calls == [videos[0].bvid]
    assert await service.deliver_once()
    separate = await store.claim()
    assert separate["payload"]["event_id"] == "13"
    assert len(separate["payload"]["text"]) == 24000
    await service.process(separate)
    assert await service.deliver_once()
    assert [m.event_id for m, _, _ in service.sender.sent] == ["11", "13"]
    assert not await store.one("SELECT 1 FROM jobs WHERE status<>'done'")
    assert not await store.claim_reply()


@pytest.mark.parametrize(
    ("overflow", "inviter"), [(False, "30001"), (True, "30001"), (True, "30000")]
)
async def test_group_video_interruption_counts_all_working_and_pending_bytes(
    service, message, videos, monkeypatch, overflow, inviter
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    service.s.group_debounce_seconds = 1
    service.s.group_debounce_max_seconds = 3
    service.s.group_policies["onebot:40000"] = "at_only"
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    store = service.store

    def incoming(mid, text, uid="30000", addressed=True):
        return message.model_copy(
            update={
                "kind": "group",
                "conversation_id": "40000",
                "event_id": mid,
                "user_id": uid,
                "text": text,
                "addressed": addressed,
            }
        )

    originals = [incoming("11", "介绍一下" * 40), incoming("12", videos[0].bvid)]
    pending = [
        incoming("13", "参考一下" * 40, inviter),
        incoming("14", "讲讲后半段", addressed=False),
    ]
    total = sum(store.groups.message_size(m) for m in originals + pending)
    service.s.max_context_bytes = (total - int(overflow)) * 2
    for item in originals:
        assert await service.accept(item) == "accepted"
    now += 4
    job = await store.claim()
    assert len(job["batch_messages"]) == 2
    for item in pending:
        assert await service.accept(item) == "accepted"
    await service.process(job)
    if overflow:
        assert service.bili.calls == [videos[0].bvid]
        assert await service.deliver_once()
    now += 4
    next_job = await store.claim()
    expected = pending if overflow else originals + pending
    assert [m["event_id"] for m in next_job["batch_messages"]] == [m.event_id for m in expected]
    await service.process(next_job)
    assert await service.deliver_once()
    assert service.bili.calls == [videos[0].bvid]
    assert [m.event_id for m, _, _ in service.sender.sent] == (["11", "13"] if overflow else ["11"])
    assert not await store.one("SELECT 1 FROM jobs WHERE status<>'done'")


async def test_requeue_count_limit_keeps_original_and_leaves_excess_pending(store, message):
    assert await store.admit(message) == "accepted"
    job = await store.claim()
    batch = store.groups.begin(job)
    batch.phase = "generating"
    for i in range(1, 18):
        followup = message.model_copy(update={"event_id": str(i), "text": f"追问{i}"})
        assert await store.admit(followup) == "accepted"
        if i == 1:
            await store.groups.interrupt(followup)
            assert batch.cancel.is_set()
    store.groups.active.pop(job["scope"])
    await store.groups.requeue_interrupted(job)
    merged = await store.claim()
    assert merged["id"] == job["id"]
    assert [m["event_id"] for m in merged["batch_messages"]] == [
        message.event_id,
        *(str(i) for i in range(1, 16)),
    ]
    await store.finish(merged["id"])
    for ref in ("16", "17"):
        separate = await store.claim()
        assert separate["payload"]["event_id"] == ref
        await store.finish(separate["id"])
    assert not await store.one("SELECT 1 FROM jobs WHERE status<>'done'")


@pytest.mark.parametrize("phase", ["before_watch", "before_merge", "after_merge", "during_watch"])
async def test_recalled_quote_does_not_drop_the_video_or_other_followups(
    service, message, videos, monkeypatch, phase
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    video = message.model_copy(update={"event_id": "11", "text": videos[0].bvid})
    service.hot.observe(message.model_copy(update={"event_id": "10", "text": "之前的消息"}))
    assert await service.accept(video) == "accepted"
    job = await service.store.claim()
    now += 1
    quote = message.model_copy(
        update={"event_id": "12", "text": "这句作废", "reply_ids": ["10"], "created_at": now}
    )

    async def withdraw():
        result = await service.accept_event(
            {
                "post_type": "notice",
                "notice_type": "friend_recall",
                "self_id": message.bot_id,
                "user_id": message.user_id,
                "message_id": "10",
                "time": now,
            }
        )
        assert result == "recalled"
        service.hot.clear(message)  # The durable check must work after a cache eviction.

    if phase == "during_watch":
        analyze = service.video_watch.analyze

        async def watch(*args, **kwargs):
            result = await analyze(*args, **kwargs)
            assert await service.accept(quote) == "accepted"
            return result

        service.video_watch.analyze = watch
    else:
        assert await service.accept(quote) == "accepted"
    if phase != "after_merge":
        await withdraw()
    merge = phase in {"before_merge", "after_merge"}
    if merge:
        followup = message.model_copy(
            update={"event_id": "13", "text": "重点看后半段", "created_at": now}
        )
        assert await service.accept(followup) == "accepted"
    await service.process(job)
    if merge:
        assert not service.bili.calls
        if phase == "after_merge":
            await withdraw()
        combined = await service.store.claim()
        assert [m["event_id"] for m in combined["batch_messages"]] == ["11", "13"]
        await service.process(combined)
    assert await service.deliver_once()
    assert service.bili.calls == [videos[0].bvid]
    assert [m.event_id for m, _, _ in service.sender.sent] == ["11"]
    if pending := await service.store.claim():
        assert pending["id"] == service.store.event_key(quote)
        await service.process(pending)
    assert not await service.store.claim_reply()
    assert not await service.store.claim()


async def test_recalled_first_quote_cannot_supply_batch_id_deadline_or_video(
    service, message, videos, monkeypatch
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    service.s.group_debounce_seconds = 1
    service.s.group_debounce_max_seconds = 2
    first = message.model_copy(
        update={"event_id": "11", "text": videos[0].bvid, "reply_ids": ["10"]}
    )
    assert await service.store.admit(first) == "accepted"
    for ref in ("21", "22", "23"):
        assert await service.store.admit(first.model_copy(update={"event_id": ref})) == "accepted"
    now += 0.2
    chat = message.model_copy(update={"event_id": "12", "created_at": now})
    assert await service.store.admit(chat) == "accepted"
    service.hot.recall(first, "10")
    now += 3
    fetch = AsyncMock(wraps=service.store.all)
    monkeypatch.setattr(service.store, "all", fetch)
    job = await service.store.claim()
    queries = [c.args[1] for c in fetch.await_args_list if "FROM message_recalls" in c.args[0]]
    assert len(queries) == 1 and len(queries[0]) == 6  # Five messages and one shared ref.
    assert job["id"] == service.store.event_key(chat)
    assert job["expires"] == chat.created_at + service.s.event_ttl_seconds
    assert job["payload"] == chat.model_dump()
    await service.process(job)
    assert not service.bili.calls
    assert await service.deliver_once()
    assert [m.event_id for m, _, _ in service.sender.sent] == ["12"]
    assert await service.store.claim() is None


@pytest.mark.parametrize("other", ["different_sender", "command", "expired", "recalled"])
async def test_video_keeps_unrelated_or_inactive_pending_messages_separate(
    service, message, videos, monkeypatch, other
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    current = message.model_copy(
        update={
            "text": videos[0].bvid,
            "kind": "group",
            "user_id": "30000",
            "conversation_id": "40000",
        }
    )
    assert await service.accept(current) == "accepted"
    job = await service.store.claim()
    pending = current.model_copy(
        update={
            "event_id": "later",
            "user_id": "30001" if other == "different_sender" else current.user_id,
            "text": "/help" if other == "command" else "聊点别的",
            "created_at": now - 235 if other == "expired" else now,
        }
    )
    assert await service.accept(pending) == "accepted"
    if other == "command":
        # A later same-sender message cannot move ahead of the command.
        followup = current.model_copy(update={"event_id": "next", "text": "再来一句"})
        assert await service.accept(followup) == "accepted"
    elif other == "recalled":
        async with service.store.transaction():
            await service.store.db.execute(
                "INSERT INTO message_recalls VALUES (?,?)", (service.store.event_key(pending), now)
            )
    now += 10
    await service.process(job)
    assert service.bili.calls == [videos[0].bvid]
    assert await service.deliver_once()
    assert [m.event_id for m, _, _ in service.sender.sent] == [current.event_id]
    next_job = await service.store.claim()
    if other == "expired":
        assert next_job is None
    else:
        assert next_job["id"] == service.store.event_key(pending)


@pytest.mark.parametrize("next_request", ["chat", "link", "lookup"])
async def test_model_watch_does_not_requeue_analysis_with_followup(
    service, message, videos, monkeypatch, next_request
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    service.ai.intent = RouteDecision("chat", tier=1)
    current = message.model_copy(
        update={"text": "看看刚才那个视频", "user_id": "30000", "conversation_id": "30000"}
    )
    analyzed = asyncio.Event()
    original_generate = service.ai.generate

    async def generate(payload, subject, **kwargs):
        if kwargs.get("summary"):
            return await original_generate(payload, subject, **kwargs)
        await call_guard(kwargs)
        if payload.get("bili_watch_status") == "done":
            if not analyzed.is_set():
                analyzed.set()
                await asyncio.Event().wait()  # The summary is ready, the rewrite is not.
            return _action_json(bubbles=["看完了喵"])
        if kwargs["message"].event_id == current.event_id or next_request == "lookup":
            return _action_json(
                bubbles=[""], bili_lookup={"mode": "watch_video", "query": videos[0].bvid}
            )
        return _action_json(bubbles=["换个话题吧"])

    service.ai.generate = generate
    assert await service.accept(current) == "accepted"
    job = await service.store.claim()
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.process(job))
        await analyzed.wait()
        now += 3
        requests = {"chat": "换个话题", "link": videos[0].url, "lookup": "再看一下那个视频"}
        text = requests[next_request]
        followup = current.model_copy(update={"event_id": "next", "text": text, "created_at": now})
        assert await service.accept(followup) == "accepted"

    assert not await service.store.claim_reply()
    pending = await service.store.claim()
    assert pending["id"] == service.store.event_key(followup)
    assert pending["payload"]["text"] == followup.text
    await service.process(pending)
    await service.deliver_once()
    expected = 1 if next_request == "chat" else 2
    assert service.bili.calls == [videos[0].bvid] * expected
    assert [m.event_id for m, _, _ in service.sender.sent] == [followup.event_id]


@pytest.mark.parametrize("reason", ["withdrawn", "expired", "command", "valid"])
async def test_live_watch_only_yields_to_an_eligible_followup(
    service, message, videos, monkeypatch, reason
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))

    def incoming(mid, text, age=0):
        return {
            "post_type": "message",
            "message_type": "private",
            "self_id": "10000",
            "user_id": "30000",
            "message_id": mid,
            "time": now - age,
            "message": [{"type": "text", "data": {"text": text}}],
        }

    started, resume = asyncio.Event(), asyncio.Event()
    analyze = service.video_watch.analyze

    async def watch(*args, **kwargs):
        result = await analyze(*args, **kwargs)
        started.set()
        await resume.wait()
        return result

    service.video_watch.analyze = AsyncMock(side_effect=watch)
    assert await service.accept_event(incoming("11", videos[0].bvid)) == "accepted"
    job = await service.store.claim()
    async with asyncio.timeout(4), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.process(job))
        await started.wait()
        now += 2
        if reason == "withdrawn":
            recall = {
                **incoming("12", ""),
                "post_type": "notice",
                "notice_type": "friend_recall",
            }
            assert await service.accept_event(recall) == "recalled"
        elif reason == "command":
            assert await service.accept_event(incoming("13", "/help")) == "accepted"
        age = service.s.event_ttl_seconds + 1 if reason == "expired" else 0
        assert await service.accept_event(incoming("12", "刚才那句作废", age)) == "accepted"
        resume.set()
    await service.deliver_once()
    while pending := await service.store.claim():
        await service.process(pending)
        await service.deliver_once()
    sent = [m.event_id for m, _, _ in service.sender.sent]
    assert ("11" in sent) == (reason != "valid")
    assert ("12" in sent) == (reason in {"valid", "command"})
    service.video_watch.analyze.assert_awaited_once()


@pytest.mark.parametrize("invitation", ["live", "recalled", "quote_recalled", "after_admission"])
async def test_group_watch_needs_a_live_invitation_to_yield_to_unaddressed_text(
    service, message, videos, monkeypatch, invitation
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    service.s.group_debounce_seconds = 2
    service.s.group_debounce_max_seconds = 5
    service.s.group_policies["onebot:40000"] = "at_only"

    def incoming(mid, uid, text, addressed=True):
        return message.model_copy(
            update={
                "kind": "group",
                "conversation_id": "40000",
                "event_id": mid,
                "user_id": uid,
                "text": text,
                "addressed": addressed,
                "created_at": now,
            }
        )

    async def withdraw(mid):
        assert (
            await service.accept_event(
                {
                    "post_type": "notice",
                    "notice_type": "group_recall",
                    "self_id": message.bot_id,
                    "group_id": "40000",
                    "operator_id": "30001",
                    "user_id": "30001",
                    "message_id": mid,
                    "time": now,
                }
            )
            == "recalled"
        )
        service.hot.clear(video)

    video = incoming("11", "30000", videos[0].bvid)
    assert await service.accept(video) == "accepted"
    now += 5
    job = await service.store.claim()
    started, resume = asyncio.Event(), asyncio.Event()
    analyze = service.video_watch.analyze

    async def watch(*args, **kwargs):
        result = await analyze(*args, **kwargs)
        started.set()
        await resume.wait()
        return result

    service.video_watch.analyze = AsyncMock(side_effect=watch)
    async with asyncio.timeout(4), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.process(job))
        await started.wait()
        now += 2
        invite = incoming("12", "30001", "看这个图")
        if invitation == "quote_recalled":
            invite = invite.model_copy(update={"reply_ids": ["10"]})
        assert await service.accept(invite) == "accepted"
        if invitation in {"recalled", "quote_recalled"}:
            await withdraw("12" if invitation == "recalled" else "10")
        if invitation == "after_admission":
            interrupt = service.store.groups.interrupt

            async def withdraw_before_interrupt(followup):
                await withdraw("12")
                await interrupt(followup)

            monkeypatch.setattr(service.store.groups, "interrupt", withdraw_before_interrupt)
        now += 1.5
        result = await service.accept(incoming("13", "30000", "吃饭去了", addressed=False))
        resume.set()
    now += 5
    await service.deliver_once()
    while pending := await service.store.claim():
        await service.process(pending)
        await service.deliver_once()
    sent = [m.event_id for m, _, _ in service.sender.sent]
    assert result == ("accepted" if invitation in {"live", "after_admission"} else "ignored")
    assert sent == (["12"] if invitation == "live" else ["11"])
    service.video_watch.analyze.assert_awaited_once()


@pytest.mark.parametrize(("after", "analyzed"), [(3, False), (250, False), (3, True), (231, True)])
async def test_direct_watch_yields_to_followup_without_replaying_analysis(
    service, message, videos, monkeypatch, after, analyzed
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    current = message.model_copy(
        update={"text": videos[0].url, "user_id": "30000", "conversation_id": "30000"}
    )
    started = asyncio.Event()
    video, analyze = service.bili.video, service.video_watch.analyze

    async def fetch(bvid):
        if not analyzed and not started.is_set():
            started.set()
            await asyncio.Event().wait()
        return await video(bvid)

    async def watch(*args, **kwargs):
        result = await analyze(*args, **kwargs)
        if analyzed and not started.is_set():
            started.set()
            await asyncio.Event().wait()
        return result

    service.video_watch.analyze = AsyncMock(side_effect=watch)
    service.bili.video = fetch
    if analyzed:
        service.s.group_debounce_seconds = 1
        service.s.group_debounce_max_seconds = 2
        intro = current.model_copy(
            update={"text": "帮我看看这个视频", "event_id": "intro", "created_at": now - 10}
        )
        assert await service.accept(intro) == "accepted"
    assert await service.accept(current) == "accepted"
    now += 3
    job = await service.store.claim()
    if analyzed:
        assert len(job["batch_messages"]) == 2
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.process(job))
        await started.wait()
        now = message.created_at + after
        followup = current.model_copy(
            update={"event_id": "followup", "text": "再聊点别的", "created_at": now}
        )
        assert await service.accept(followup) == "accepted"
        assert service.store.groups.active[job["scope"]].cancel.is_set()

    await service.deliver_once()
    assert not service.sender.sent
    now += 3
    pending = await service.store.claim()
    merge = not analyzed and after < service.s.event_ttl_seconds
    anchor = current if merge else followup
    assert pending["id"] == service.store.event_key(anchor)
    if merge:
        assert [m["event_id"] for m in pending["batch_messages"]] == [current.event_id, "followup"]
    await service.process(pending)
    await service.deliver_once()
    assert [m.event_id for m, _, _ in service.sender.sent] == [anchor.event_id]
    assert service.video_watch.analyze.await_count == int(analyzed or merge)


@pytest.mark.parametrize("kind", ["group", "private"])
@pytest.mark.parametrize("condition", ["expired", "revoked", "current"])
async def test_poke_rechecks_video_window_and_authorization_on_fallback(
    settings, message, monkeypatch, kind, condition
):
    now = message.created_at + 250
    monkeypatch.setattr(time, "time", lambda: now)
    current = message.model_copy(
        update={"kind": kind, "conversation_id": "40000" if kind == "group" else message.user_id}
    )

    async def issue(action, params):
        nonlocal now
        if action != "send_poke":
            if condition == "expired":
                now = message.created_at + 901
            raise Rejected("onebot_action_unsupported")

    wire = SimpleNamespace(call=AsyncMock(side_effect=issue))
    guard = AsyncMock(side_effect=[True, condition != "revoked"])
    async with httpx.AsyncClient() as http:
        sender = Sender(settings, http, wire)
        with current.outbox_deadline(message.created_at + 900):
            if condition == "current":
                assert await sender.send_poke(current, current.user_id, before_send=guard)
            else:
                with pytest.raises(Rejected, match="reply_invalidated"):
                    await sender.send_poke(current, current.user_id, before_send=guard)
    expected = ["group_poke" if kind == "group" else "friend_poke"]
    if condition == "current":
        expected.append("send_poke")
    assert [call.args[0] for call in wire.call.await_args_list] == expected


@pytest.mark.parametrize(("followup_after", "original_ttl"), [(3, 240), (250, 240), (35, 30)])
async def test_interrupted_video_lookup_does_not_extend_a_followup_chat(
    service, message, videos, monkeypatch, followup_after, original_ttl
):
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    service.ai.intent = RouteDecision("chat", tier=1)
    watching = asyncio.Event()
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    current = message.model_copy(
        update={"text": "看看刚才那个视频", "user_id": "30000", "conversation_id": "30000"}
    )

    async def generate(payload, subject, **kwargs):
        await call_guard(kwargs)
        if watching.is_set():
            return _action_json(bubbles=["好的，不看了"])
        return _action_json(
            bubbles=[""], bili_lookup={"mode": "watch_video", "query": videos[0].bvid}
        )

    async def wait_for_followup(bvid):
        watching.set()
        await asyncio.Event().wait()

    service.ai.generate = generate
    service.bili.video = wait_for_followup
    service.s.event_ttl_seconds = original_ttl
    assert await service.accept(current) == "accepted"
    service.s.event_ttl_seconds = 240
    job = await service.store.claim()
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.process(job))
        await watching.wait()
        assert job["expires"] == current.created_at + 900
        now += followup_after
        followup = current.model_copy(
            update={"event_id": "followup", "text": "不用看了，聊点别的", "created_at": now}
        )
        assert await service.accept(followup) == "accepted"

    requeued = await service.store.claim()
    anchor = current if followup_after < original_ttl else followup
    assert requeued["id"] == service.store.event_key(anchor)
    await service.process(requeued)
    now = current.created_at + 250
    await service.deliver_once()
    row = await service.store.one("SELECT status,expires FROM outbox WHERE id=?", (requeued["id"],))
    assert row["expires"] == requeued["expires"] == anchor.created_at + service.s.event_ttl_seconds
    if followup_after < original_ttl:
        assert not service.sender.sent
        assert row["status"] == "expired"
    else:
        assert row["status"] == "sent"
        assert [m.event_id for m, _, _ in service.sender.sent] == [followup.event_id]


@pytest.mark.parametrize("route", ["link", "lookup"])
@pytest.mark.parametrize(
    "interrupt", [None, "expired", "shortened", "muted", "recalled", "persisted_recall", "reset"]
)
async def test_video_reply_rechecks_before_onebot_retry(
    service, message, videos, monkeypatch, route, interrupt
):
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    if route == "lookup":
        service.ai.intent = RouteDecision("chat", tier=1)
        original_generate = service.ai.generate

        async def generate(payload, subject, **kwargs):
            if kwargs.get("summary"):
                return await original_generate(payload, subject, **kwargs)
            await call_guard(kwargs)
            if payload.get("bili_watch_status") == "done":
                return _action_json(bubbles=["看完了喵"])
            return _action_json(
                bubbles=[""], bili_lookup={"mode": "watch_video", "query": videos[0].bvid}
            )

        service.ai.generate = generate
    text = videos[0].url if route == "link" else "帮我看看你刚说的那个视频讲了啥"
    current = message.model_copy(
        update={"text": text, "user_id": "30000", "conversation_id": "30000"}
    )
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    fetch_video = service.bili.video

    async def slow_video(bvid):
        nonlocal now
        now += 250
        return await fetch_video(bvid)

    service.bili.video = slow_video
    job = await run_message(service, current)
    assert now == message.created_at + 250
    assert job["expires"] == message.created_at + 900
    waiting = asyncio.Event()
    peer = Peer()
    wire = WebSocketTransport(ws_settings(service.s))
    retry = wire.send_onebot_action_with_retry

    async def wait_for_connection(*args, **kwargs):
        waiting.set()
        return await retry(*args, **kwargs)

    wire.send_onebot_action_with_retry = wait_for_connection
    async with httpx.AsyncClient() as http:
        service.sender = Sender(service.s, http, wire)
        try:
            async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                delivery = group.create_task(service.deliver_once())
                await waiting.wait()
                if interrupt == "expired":
                    now = message.created_at + 901
                elif interrupt == "shortened":
                    async with service.store.transaction():
                        await service.store.db.execute(
                            "UPDATE outbox SET expires=? WHERE id=?", (now - 1, job["id"])
                        )
                elif interrupt == "muted":
                    service.s.muted_user_ids.add(current.user_id)
                elif interrupt == "reset":
                    await service.sessions.clear(current)
                elif interrupt == "recalled":
                    service.hot.recall(current, current.event_id)
                elif interrupt == "persisted_recall":
                    async with service.store.transaction():
                        await service.store.db.execute(
                            "INSERT INTO message_recalls VALUES (?,?)",
                            (service.store.event_key(current), now),
                        )
                await peer.login(wire)
                if interrupt is None:
                    request = await peer.outgoing.get()
                    assert request["action"] == "send_private_msg"
                    await peer.incoming.put(response(request, {"message_id": 123}))
            assert delivery.result()
        finally:
            await wire.close()
    sent = [r["action"] for r in peer.sent if r["action"].startswith("send_")]
    assert sent == (["send_private_msg"] if interrupt is None else [])
    row = await service.store.one("SELECT status FROM outbox WHERE id=?", (job["id"],))
    assert row["status"] == ("sent" if interrupt is None else "cancelled")


@pytest.mark.parametrize("interrupt", [None, "expired", "revoked"])
async def test_qq_video_reply_rechecks_after_token_lookup(
    service, message, videos, monkeypatch, interrupt
):
    await service.video_watch.set_config(VideoWatchConfig(enabled=True, daily_limit=0))
    service.s.qq_allowed_users.add("user-openid")
    current = message.model_copy(
        update={
            "platform": "qq",
            "bot_id": service.s.qq_app_id,
            "user_id": "user-openid",
            "conversation_id": "user-openid",
            "text": videos[0].url,
        }
    )
    job = await run_message(service, current)
    now = message.created_at + 250
    monkeypatch.setattr(time, "time", lambda: now)
    calls = []

    def handler(request):
        nonlocal now
        calls.append(request.url.path)
        if request.url.path.endswith("getAppAccessToken"):
            if interrupt == "expired":
                now = message.created_at + 901
            elif interrupt == "revoked":
                service.s.qq_allowed_users.clear()
            return httpx.Response(200, json={"access_token": "test-only", "expires_in": 7200})
        return httpx.Response(200, json={"id": "sent-id"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        service.sender = Sender(service.s, http)
        assert await service.deliver_once()
    assert calls == ["/app/getAppAccessToken"] + (
        ["/v2/users/user-openid/messages"] if interrupt is None else []
    )
    row = await service.store.one("SELECT status FROM outbox WHERE id=?", (job["id"],))
    assert row["status"] == ("sent" if interrupt is None else "cancelled")


async def test_outbox_deadline_is_local_to_one_message_and_delivery(message):
    other = message.model_copy()
    original = message.model_dump()
    resumed = asyncio.Event()

    async def later():
        await resumed.wait()
        return message.reply_deadline(240)

    with message.outbox_deadline(message.created_at + 3600):
        assert message.reply_deadline(240) == message.created_at + 900
        assert other.reply_deadline(240) == message.created_at + 240
        assert message.model_dump() == original
        with message.outbox_deadline(message.created_at + 90):
            assert message.reply_deadline(240) == message.created_at + 90
        assert message.reply_deadline(240) == message.created_at + 900
        background = asyncio.create_task(later())
    resumed.set()
    assert await background == message.created_at + 240
    assert message.reply_deadline(240) == message.created_at + 240


async def test_older_host_still_rejects_expired_direct_send(message, settings, monkeypatch):
    monkeypatch.delattr(type(message), "reply_deadline")
    monkeypatch.setattr(time, "time", lambda: message.created_at + 250)
    async with httpx.AsyncClient() as http:
        sender = Sender(settings, http)
        with pytest.raises(Rejected, match="reply_expired"):
            await sender.send(message, "已超时")
