"""Retention, admission and budget checks on the per-message SQLite paths."""

import time
from decimal import Decimal

import pytest

from hakimi.service import Service
from tests.fakes import FakeBili, FakeGateway, FakeSender


@pytest.fixture
def group(message):
    return message.model_copy(
        update={
            "kind": "group",
            "conversation_id": "40000",
            "user_id": "30000",
            "text": "补充一句",
        }
    )


async def test_recent_receipts_expire_and_keep_newest_at_equal_timestamps(store, group):
    attention = store.runtime.attention
    now = time.time()
    async with store.transaction():
        await store.db.executemany(
            "INSERT INTO sent_bot_receipts VALUES (?,?)",
            [(str(i), now - 1) for i in range(10000)] + [("expired", now - 8 * 86400)],
        )
    await attention.record_sent(group, {"message_id": 42})
    assert (await store.one("SELECT COUNT(*) FROM sent_bot_receipts"))[0] == 10000
    assert not await store.one("SELECT 1 FROM sent_bot_receipts WHERE id IN ('0','expired')")
    assert await store.one(
        "SELECT 1 FROM sent_bot_receipts WHERE id=?", (attention.key(group, "42"),)
    )


@pytest.mark.parametrize(
    ("table", "per_group", "total"),
    [("gateway_group_context", 24, 10000), ("group_recent_messages", 50, 1000)],
)
async def test_context_caps_apply_in_order_and_isolate_groups(
    store, group, table, per_group, total
):
    if table == "gateway_group_context":
        filters = store.runtime.filters
        await filters.initialize()
        scope, remember = filters._group_scope(group), filters.remember_group
    else:
        scope, remember = store.session_scope(group), store.groups.observe
    now = time.time()
    rows = [("expired", "other", now - 8 * 86400), ("oldest", "other", now - 10)]
    rows.extend((f"m{i}", scope, now - 1) for i in range(per_group))
    rows.extend((f"e{i}", f"g{i // per_group}", now - 1) for i in range(total - per_group))
    async with store.transaction():
        await store.db.executemany(
            f"INSERT INTO {table}(event,scope,at,event_at,payload) VALUES (?,?,?,?,?)",
            ((event, key, at, at, b"unused") for event, key, at in rows),
        )
    await remember(group)
    assert (await store.one(f"SELECT COUNT(*) FROM {table}"))[0] == total
    assert not await store.one(f"SELECT 1 FROM {table} WHERE event IN ('expired','oldest','m0')")
    assert await store.one(f"SELECT 1 FROM {table} WHERE event='e0'")
    assert await store.one(f"SELECT 1 FROM {table} WHERE event=?", (store.event_key(group),))


@pytest.mark.parametrize("open_batch", [False, True])
async def test_continuation_observes_group_once(settings, store, group, open_batch):
    settings.group_policies["onebot:40000"] = "at_only"
    settings.group_debounce_seconds = 1.8
    settings.group_debounce_max_seconds = 3.5
    service = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    statements = []
    try:
        if open_batch:
            assert await service.accept(group) == "accepted"
        followup = group.model_copy(update={"addressed": False, "event_id": "followup"})
        await store.db.set_trace_callback(statements.append)
        result = await service.accept(followup)
    finally:
        await store.db.set_trace_callback(None)
        await service.stop()
    assert result == ("accepted" if open_batch else "ignored")
    for table in ("group_recent_messages", "gateway_group_context"):
        assert sum(f"INSERT OR IGNORE INTO {table}" in sql for sql in statements) == 1
        assert await store.one(f"SELECT 1 FROM {table} WHERE event=?", (store.event_key(followup),))


@pytest.mark.parametrize("lane", ["chat", "patrol", "admin", "memory", "proactive"])
async def test_check_only_aggregates_required_budget_limits(store, lane):
    statements = []
    await store.db.set_trace_callback(statements.append)
    try:
        assert await store.can_reserve("alice", lane, Decimal("0.001"))
    finally:
        await store.db.set_trace_callback(None)
    lane_sums = [sql for sql in statements if "SUM(amount)" in sql and "AND lane=" in sql]
    assert len(lane_sums) == (0 if lane == "chat" else 1)
    if lane_sums:
        assert f"lane='{lane}'" in lane_sums[0]


async def test_review_holds_still_count_towards_user_and_proactive_limits(store):
    day = store.local_now().date().isoformat()
    store.s.user_daily_usd = store.s.proactive_daily_usd = Decimal("0.05")
    async with store.transaction():
        await store.db.execute(
            "INSERT INTO owner_digest_review_holds VALUES (?,?,?,?)",
            ("hold", day, "alice", 40000),
        )
    assert await store._budget_refusal(day, "alice", "chat", 10001) == "user_daily"
    assert await store._budget_refusal(day, "bob", "proactive", 10001) == "proactive_daily"
    assert await store._budget_refusal(day, "bob", "chat", 10001) == ""
    assert await store._budget_refusal(day, "alice", "proactive", 10000) == ""
