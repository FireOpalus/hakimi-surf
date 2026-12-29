import asyncio
import json
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from hakimi.life_engine import LifeEngine, LifeEngineConfig
from hakimi.modules.adapters import Sender
from hakimi.proactive_dm import TEST_MESSAGE
from hakimi.roaming_logger import PatrolDiary
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi.social_policy import SocialProactivePolicy
from hakimi.store import Store
from tests.fakes import FakeBili, FakeGateway


def stamp(value):
    return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


class Wire:
    def __init__(self):
        self.ready = asyncio.Event()
        self.ready.set()
        self.calls = []
        self.fail = False
        self.confirm = True
        self.hook = None

    async def call(self, action, params):
        self.calls.append((action, params))
        if self.hook:
            await self.hook()
        if self.fail:
            raise TimeoutError("private exception detail must never be exposed")
        return {"message_id": len(self.calls)} if self.confirm else {}


@pytest.fixture
async def dm(settings, store):
    settings.owner_qq_id = "20000"
    settings.onebot_mode = "ws_reverse"
    clock = [stamp("2026-11-14T12:00:00")]
    wire = Wire()
    async with httpx.AsyncClient() as http:
        svc = Service(settings, store, FakeGateway(), FakeBili(), Sender(settings, http, wire))
        module = svc.proactive
        module.clock = lambda: clock[0]
        svc.life_engine = LifeEngine(svc, clock=module.clock)
        svc.world_state.clock = module.clock
        await svc.life_engine.initialize()
        module.time = clock
        svc.proactive = module
        await module.initialize()
        yield module
        await svc.stop()


async def slot(dm, kind="companion", *, due=None):
    now = dm.clock()
    key = "slot-" + kind
    async with dm.store.transaction():
        await dm.store.db.execute(
            "INSERT INTO proactive_schedule VALUES (?,?,?,?,?,?,'planned',NULL)",
            (
                key,
                dm.scope,
                dm.local().date().isoformat(),
                kind,
                due if due is not None else now,
                now + 7200,
            ),
        )
    return key


async def queued(dm):
    return await dm.store.all("SELECT * FROM pending_owner_dms ORDER BY created,rowid")


@pytest.mark.parametrize("target", [30000, 40000, "20000", True, 20000.0])
async def test_lowest_sender_rejects_non_owner_and_non_numeric_types(dm, target):
    with pytest.raises(Rejected):
        await dm.service.sender.send_owner_dm(target, "must not send")
    assert not dm.service.sender.onebot.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "group", "conversation_id": "40000"},
        {"user_id": "30000", "conversation_id": "30000"},
        {
            "platform": "qq",
            "bot_id": "99999",
            "user_id": "user-openid",
            "conversation_id": "user-openid",
        },
    ],
)
async def test_legacy_proactive_sender_cannot_bypass_target_guard(dm, changes):
    dm.s.onebot_owner_ids.add("30000")  # Even a legacy administrator is not OWNER_QQ_ID.
    with pytest.raises(Rejected):
        await dm.service.sender._send_once(dm.target().model_copy(update=changes), "x", True)
    assert not dm.service.sender.onebot.calls


async def test_zero_token_test_appends_only_confirmed_owner_assistant(dm):
    result = await dm.test_dm()
    assert result["status"] == "sent"
    wire = dm.service.sender.onebot
    assert wire.calls[0][0] == "send_private_msg" and wire.calls[0][1]["user_id"] == 20000
    messages = (await dm.service.sessions.snapshot(dm.target()))["recent_messages"]
    assert [(x["role"], x["text"]) for x in messages] == [("assistant", TEST_MESSAGE)]
    group = dm.target().model_copy(update={"kind": "group", "conversation_id": "40000"})
    member = dm.target().model_copy(update={"user_id": "30000", "conversation_id": "30000"})
    assert not (await dm.service.sessions.snapshot(group))["recent_messages"]
    assert not (await dm.service.sessions.snapshot(member))["recent_messages"]
    assert not dm.service.ai.calls and not dm.service.compressor.tasks
    assert not await dm.store.all("SELECT * FROM ledger")
    assert (await queued(dm))[0]["payload"] is None


@pytest.mark.parametrize("mode", ["timeout", "missing_ack"])
async def test_ambiguous_send_never_replays_or_writes_memory(dm, mode):
    wire = dm.service.sender.onebot
    wire.fail, wire.confirm = mode == "timeout", mode != "missing_ack"
    result = await dm.test_dm()
    assert result["status"] == "uncertain"
    assert not (await dm.service.sessions.snapshot(dm.target()))["recent_messages"]
    wire.fail, wire.confirm = False, True
    await dm.initialize()
    assert not await dm.deliver_once()
    assert len(wire.calls) == 1


async def test_offline_queue_encrypted_then_fifo_after_reconnect(dm):
    dm.service.sender.onebot.ready.clear()
    first = await dm.test_dm()
    dm.time[0] += 1
    second = await dm.alert("example", "BOISER，测试运维状态")
    assert first["status"] == "pending" and len(await queued(dm)) == 2
    assert TEST_MESSAGE.encode() not in (await queued(dm))[0]["payload"]
    assert not (await dm.service.sessions.snapshot(dm.target()))["recent_messages"]
    dm.service.sender.onebot.ready.set()
    await dm.on_connection(True)
    assert dm.wakeup.is_set()
    await dm.deliver_once()
    await dm.deliver_once()
    assert await dm.delivery_status(first["id"]) == await dm.delivery_status(second) == "sent"
    texts = [params["message"][0]["data"]["text"] for _, params in dm.service.sender.onebot.calls]
    assert texts == [TEST_MESSAGE, "BOISER，测试运维状态"]


async def test_offline_world_digest_expires_at_end_of_active_day(dm):
    dm.time[0] = stamp("2026-11-14T23:20:00")
    dm.service.sender.onebot.ready.clear()
    result = await dm.prepare_digest(automatic=True, expires=stamp("2026-11-14T23:30:00"))
    assert result["status"] == "queued"
    dm.time[0] = stamp("2026-11-15T08:30:00")
    dm.service.sender.onebot.ready.set()
    await dm.deliver_once()
    assert await dm.delivery_status(result["id"]) == "expired"
    assert not dm.service.sender.onebot.calls


async def test_alert_expires_at_twelve_hours(dm):
    dm.service.sender.onebot.ready.clear()
    key = await dm.alert("test", "本地模板")
    dm.time[0] += 43200
    dm.service.sender.onebot.ready.set()
    assert not await dm.deliver_once()
    assert await dm.delivery_status(key) == "expired"


@pytest.mark.parametrize(
    "time_text,quiet",
    [("23:29", False), ("23:30", True), ("00:00", True), ("08:29", True), ("08:30", False)],
)
def test_quiet_boundaries(time_text, quiet):
    assert LifeEngineConfig().quiet(datetime.fromisoformat("2026-11-14T" + time_text)) is quiet


@pytest.mark.parametrize(
    "override",
    [
        {"max_per_day": 0},
        {"max_per_day": 3},
        {"max_per_day": True},
        {"quiet_hours": "08:30-08:30"},
        {"quiet_hours": "24:00-10:00"},
        {"daily_digest_time": "7:00"},
        {"target": "40000"},
    ],
)
def test_invalid_policy_is_rejected(override):
    with pytest.raises(ValidationError):
        LifeEngineConfig(**override)


async def test_restart_retires_old_timers_without_polling_or_sending(dm):
    await slot(dm)
    await slot(dm, "digest")
    async with dm.store.transaction():
        await dm._insert("old", "companion", "旧问候", dm.clock() + 3600, dm.clock())
    alert = await dm.alert("ops", "例行告警")
    await dm.initialize()
    await dm.tick()
    assert not await dm.store.all("SELECT id FROM proactive_schedule")
    assert await dm.delivery_status("old") == "cancelled"
    assert await dm.delivery_status(alert) == "pending"
    assert not dm.service.ai.calls
    assert not dm.service.sender.onebot.calls


@pytest.mark.parametrize(
    "changes,skip",
    [
        ({}, True),
        ({"kind": "group", "conversation_id": "40000"}, False),
        ({"user_id": "30000", "conversation_id": "30000"}, False),
    ],
)
async def test_only_owner_private_activity_skips_before_any_paid_call(dm, changes, skip):
    await dm.note_activity(dm.target().model_copy(update=changes))
    ticket = {"action_type": "qq.speak", "origin": "planner"}
    policy = SocialProactivePolicy(dm.service, "onebot", lambda: dm.s.onebot_self_id)
    assert await policy.owner_recently_active(ticket, dm.clock() + 10799) is skip
    assert not await policy.owner_recently_active(ticket, dm.clock() + 10800)
    assert not dm.service.ai.calls


async def test_all_model_work_skipped_when_hard_stopped_but_templates_send(dm):
    await dm.store.db.execute("INSERT INTO meta VALUES ('budget_overrun','1')")
    assert (await dm.manual_digest())["reason"] == "budget_hard_stop"
    await dm.check_alerts()
    await dm.deliver_once()
    assert (await dm.test_dm())["status"] == "sent"
    assert not dm.service.ai.calls and not await dm.store.all("SELECT * FROM ledger")
    assert len(dm.service.sender.onebot.calls) == 2


async def test_budget_and_provider_alerts_persist_cooldown_and_reset(dm):
    dm.s.daily_usd = Decimal("1")
    dm.s.user_daily_usd = Decimal("2")
    await dm.store.reserve("test", "chat", Decimal(".85"))
    for _ in range(3):
        await dm.store.runtime.provider_result("bilibili_412", True)
    for _ in range(5):
        await dm.store.runtime.provider_result("gemini_chat", True)
    await dm.check_alerts()
    assert len(await queued(dm)) == 3
    await dm.initialize()
    await dm.check_alerts()
    assert len(await queued(dm)) == 3
    await dm.store.reserve("test", "chat", Decimal(".15"))
    await dm.check_alerts()
    assert len(await queued(dm)) == 4
    await dm.store.runtime.provider_result("bilibili_412", False)
    await dm.store.runtime.provider_result("gemini_chat", False)
    dm.time[0] += 21601
    await dm.check_alerts()
    assert len(await queued(dm)) == 4  # Budget once per local day, recovered providers silent.
    assert not dm.service.ai.calls


async def test_long_disconnect_alert_only_after_real_recovery(dm):
    await dm.on_connection(True)
    assert not await queued(dm)
    await dm.on_connection(False)
    dm.time[0] += 299
    await dm.on_connection(True)
    assert not await queued(dm)
    await dm.on_connection(False)
    dm.time[0] += 301
    await dm.on_connection(True)
    assert len(await queued(dm)) == 1
    await dm.on_connection(True)
    assert len(await queued(dm)) == 1
    assert not dm.service.ai.calls


async def test_daily_digest_public_sources_only_once_and_owner_medium(dm):
    svc = dm.service
    svc.diary = PatrolDiary(dm.s, dm.store)
    await svc.diary.initialize()
    dm.s.roaming_enabled = True
    await svc.diary.patrol("video", "公开科学内容", now=dm.clock())
    await svc.sessions.remember(dm.target(), "secret-private-sentinel", "private response")

    # A poisoned notebook accessor must not even be touched by this path.
    class Notebook:
        def for_message(self, _):
            raise AssertionError("Private notebook was accessed")

    svc.notebook = Notebook()
    result = await dm.manual_digest()
    assert result["delivery"] == "sent"
    calls = svc.ai.calls
    assert [c[0] for c in calls] == ["screen", "generate"]
    assert "公开科学内容" in str(calls) and "secret-private-sentinel" not in str(calls)
    assert calls[-1][3]["scenario"] == "owner_digest"
    assert calls[-1][3]["message"]["user_id"] == "20000"
    assert "今日 API 约 $" in svc.sender.onebot.calls[-1][1]["message"][0]["data"]["text"]
    await dm.manual_digest()
    await dm.tick()
    assert len(svc.ai.calls) == 2 and len(svc.sender.onebot.calls) == 1


async def test_failed_source_gate_never_generates_or_retries(dm):
    dm.service.ai.block_purpose = "source"
    result = await dm.manual_digest()
    assert result["status"] == "failed"
    dm.service.ai.block_purpose = None
    await dm.manual_digest()
    assert [c[0] for c in dm.service.ai.calls] == ["screen"]
    assert not dm.service.sender.onebot.calls


async def test_config_disable_cancels_pending_and_survives_store_restart(dm):
    dm.service.sender.onebot.ready.clear()
    result = await dm.test_dm()
    await dm.service.life_engine.set_config({"owner_delivery_enabled": False})
    await dm.tick()
    assert await dm.delivery_status(result["id"]) == "cancelled"
    restored = LifeEngine(dm.service, clock=dm.clock)
    await restored.initialize()
    assert restored.config.owner_delivery_enabled is False
    await dm.service.life_engine.set_config(None)
    assert dm.delivery_enabled
    assert not dm.service.ai.calls


async def test_confirmed_memory_recovery_is_idempotent_and_reset_wins(dm, monkeypatch):
    original = dm.service.sessions.remember_assistant

    async def crash(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("simulate crash between the two databases")

    monkeypatch.setattr(dm.service.sessions, "remember_assistant", crash)
    with pytest.raises(RuntimeError):
        await dm.test_dm()
    row = (await queued(dm))[0]
    assert row["status"] == "delivered"
    assert len((await dm.service.sessions.snapshot(dm.target()))["recent_messages"]) == 1
    monkeypatch.setattr(dm.service.sessions, "remember_assistant", original)
    await dm.initialize()
    assert await dm.delivery_status(row["id"]) == "sent"
    assert len((await dm.service.sessions.snapshot(dm.target()))["recent_messages"]) == 1
    assert len(dm.service.sender.onebot.calls) == 1
    epoch = (await dm.service.sessions.snapshot(dm.target()))["epoch"]
    await dm.service.sessions.clear(dm.target())
    assert not await original(dm.target(), "stale", "different-receipt", expected_epoch=epoch)
    assert not (await dm.service.sessions.snapshot(dm.target()))["recent_messages"]


async def test_owner_reply_waits_for_confirmed_proactive_memory(dm):
    wire = dm.service.sender.onebot
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait_for_ack():
        entered.set()
        await release.wait()

    wire.hook = wait_for_ack
    sending = asyncio.create_task(dm.test_dm())
    await entered.wait()
    msg = dm.target().model_copy(update={"event_id": "reply", "text": "收到，继续说"})
    # Actual admission timestamps use wall clock, unrelated to our scheduler clock.
    import time

    msg = msg.model_copy(update={"created_at": time.time()})
    assert await dm.service.accept(msg) == "accepted"
    job = await dm.store.claim()
    processing = asyncio.create_task(dm.service.handle_message(job))
    await asyncio.sleep(0)
    assert not dm.service.ai.calls
    release.set()
    await sending
    await processing
    assert TEST_MESSAGE in json.dumps(dm.service.ai.calls, ensure_ascii=False, default=str)


async def test_cumulative_budget_settlement_and_pruning_preserves_total(settings):
    settings.daily_usd = Decimal("100")
    settings.monthly_usd = Decimal("100")
    settings.user_daily_usd = Decimal("100")
    store = Store(settings)
    await store.open()
    try:
        reservation = await store.reserve("x", "chat", Decimal("50"))
        await store.settle(reservation, Decimal("45"))
        await store.db.execute("UPDATE ledger SET day='2000-01-01'")
        await store.prune()
        status = await store.budget_status()
        assert status["total"] == 45_000_000
        assert "total_limit" not in status
        assert status["hard_stop"] is False
        await store.reserve("x", "chat", Decimal("1"))
        assert (await store.budget_status())["hard_stop"] is False
    finally:
        await store.close()
    store = Store(settings)
    await store.open()
    try:
        assert (await store.budget_status())["total"] == 46_000_000
    finally:
        await store.close()


async def test_real_bilibili_patrol_412_streak_excludes_backoff_and_resets(dm):
    from hakimi.modules.bilibili import Bilibili

    statuses = iter([412, 412, 412, 200])

    def handler(request):
        return httpx.Response(next(statuses), json={"code": 0, "data": {}})

    dm.s.bilibili_enabled = True
    dm.s.bilibili_min_interval_seconds = 0
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        bili = Bilibili(dm.s, http, runtime=dm.store.runtime)
        for _ in range(3):
            bili.blocked_until = 0
            with pytest.raises(Rejected):
                await bili._get("/x/space/arc/search", {}, "up:123", 0)
        with pytest.raises(Rejected, match="bilibili_circuit_open"):
            await bili._get("/x/space/arc/search", {}, "up:123", 0)
        assert (
            await dm.store.one(
                "SELECT failures FROM operational_health WHERE provider='bilibili_412'"
            )
        )[0] == 3
        bili.blocked_until = 0
        await bili._get("/x/space/arc/search", {}, "up:123", 0)
        assert (
            await dm.store.one(
                "SELECT failures FROM operational_health WHERE provider='bilibili_412'"
            )
        )[0] == 0


async def test_budget_daily_85_and_100_alerts_do_not_use_models(dm):
    dm.s.daily_usd = Decimal("1")
    dm.s.monthly_usd = dm.s.user_daily_usd = Decimal("10")
    await dm.store.reserve("test", "chat", Decimal(".85"))
    await dm.check_alerts()
    await dm.store.reserve("test", "chat", Decimal(".15"))
    await dm.check_alerts()
    await dm.check_alerts()
    keys = [r[0] for r in await dm.store.all("SELECT alert_key FROM alert_cooldown")]
    assert (
        len(keys) == 2
        and any("budget_daily_85" in k for k in keys)
        and any("budget_daily_100" in k for k in keys)
        and not any("budget_total_" in k for k in keys)
    )
    assert not dm.service.ai.calls


async def test_monthly_budget_alerts_use_templates_and_deduplicate(dm):
    dm.s.monthly_usd = Decimal("1")
    dm.s.daily_usd = dm.s.user_daily_usd = Decimal("10")
    await dm.store.reserve("test", "chat", Decimal(".85"))
    await dm.check_alerts()
    await dm.store.reserve("test", "chat", Decimal(".15"))
    await dm.check_alerts()
    await dm.check_alerts()
    keys = [r[0] for r in await dm.store.all("SELECT alert_key FROM alert_cooldown")]
    assert len(keys) == 2
    assert any("budget_monthly_85" in key for key in keys)
    assert any("budget_monthly_100" in key for key in keys)
    assert not dm.service.ai.calls


async def test_upgrade_inherits_private_activity_and_migrates_only_owner_outbox(dm):
    import time

    dm.time[0] = time.time()
    target = dm.target().model_copy(update={"event_id": "before-upgrade", "text": "刚聊过"})
    await dm.store.admit(target)
    await dm.store.enqueue_reply("old-owner", target, "旧巡逻摘要", proactive=True)
    other = target.model_copy(update={"user_id": "30000", "conversation_id": "30000"})
    await dm.store.enqueue_reply("old-other", other, "不能主动投递", proactive=True)
    await dm.initialize()
    state = await dm.store.one(
        "SELECT last_private_at FROM owner_dm_state WHERE scope=?", (dm.scope,)
    )
    assert dm.clock() - state[0] < 1
    assert await dm.delivery_status("old-owner") == "pending"
    assert await dm.delivery_status("old-other") == "not_queued"
    assert (await dm.store.one("SELECT status FROM outbox WHERE id='old-other'"))[0] == "cancelled"
    assert not dm.service.ai.calls


async def test_expire_and_disable_public_api_and_qq_on_switch(dm, monkeypatch):
    dm.service.sender.onebot.ready.clear()
    expiring_id = await dm.enqueue("test", "soon-expired", expires=dm.clock() + 60)
    dm.time[0] += 60
    await dm.expire_and_disable()
    assert await dm.delivery_status(expiring_id) == "expired"

    # Legacy private alias keeps delegating to the public method.
    alias_id = await dm.enqueue("test", "alias-expired", expires=dm.clock() + 60)
    dm.time[0] += 60
    await dm._expire_and_disable()
    assert await dm.delivery_status(alias_id) == "expired"

    # QQSocialModule.on_switch uses the public expire_and_disable() method.
    pending_id = await dm.enqueue("test", "cancel-on-switch", expires=dm.clock() + 3600)
    dm.wakeup.clear()
    called: list[str] = []
    original = dm.expire_and_disable

    async def spy_expire():
        called.append("public")
        await original()

    monkeypatch.setattr(dm, "expire_and_disable", spy_expire)
    qq = dm.service.modules.get("qq_social")
    qq.enabled = False
    await qq.on_switch(dm.service)
    assert called == ["public"]
    assert dm.wakeup.is_set()
    assert await dm.delivery_status(pending_id) == "cancelled"


def _digest_item(**changes):
    return {
        "kind": "owner_digest",
        "id": "digest.1",
        "day": "2026-11-14",
        "body": "发现了新星图。http://invalid.local/private",
        "daily_longnick": "跟着星星回家",
        "created_at": "2026-11-14T22:55:00+08:00",
        **changes,
    }


async def _digest_ingest(dm, *items):
    dm.s.automation_bridge_enabled = True
    dm.time[0] = stamp("2026-11-14T23:20:00")
    return await dm.service.automation_bridge.ingest_payload(
        {"schema_version": 1, "items": list(items)}, now=dm.clock()
    )


async def test_automation_digest_sealed_latest_single_delivery_and_presence(dm, monkeypatch):
    from unittest.mock import AsyncMock

    svc = dm.service
    presence = AsyncMock()
    monkeypatch.setattr(svc.modules, "presence_enabled_for", lambda _: True)
    monkeypatch.setattr(svc.modules, "apply_presence", presence)
    item = _digest_item()
    old = _digest_item(id="old", body="更早的版本。", created_at="2026-11-14T21:00:00+08:00")
    result = await _digest_ingest(dm, {**old, "id": "original"}, item, old, item)
    assert [r["status"] for r in result["results"]] == ["applied", "applied", "skipped", "skipped"]
    assert [c[0] for c in svc.ai.calls] == ["screen"] * 3
    svc.ai.calls.clear()
    row = await dm.store.one("SELECT * FROM automation_staging")
    assert row["item_id"] == item["id"] and "新星图".encode() not in row["payload"]
    before = await svc.automation_bridge.build_export_payload(now=dm.clock())
    assert "新星图" not in str(before)
    assert before["owner_digest_context"] == {
        "day": item["day"],
        "generated": False,
        "attempted": False,
        "presence_enabled": True,
        "approximate_api_usd_including_reservations": "0.0000",
    }
    async with dm.store.transaction():
        await dm.store.db.execute(
            "INSERT INTO ledger VALUES ('reservation',?,'s','chat',125000,125000,'reserved')",
            (item["day"],),
        )
    assert await dm.has_digest_attempt(dm.clock())
    first, second = await asyncio.gather(
        dm.prepare_digest(automatic=True), dm.prepare_digest(automatic=True)
    )
    assert first["id"] == second["id"]
    rows = await queued(dm)
    assert len(rows) == 1 and "新星图".encode() not in rows[0]["payload"]
    text = dm.store.vault.open(first["id"], rows[0]["payload"])["text"]
    assert text == svc.output(
        "2026-11-14 巡逻小报\n发现了新星图。\n"
        "今日 API 约 $0.1250（本地估算，含预留，不含本次汇报）。"
    )
    presence.assert_awaited_once_with(item["daily_longnick"], kind="digest", platform="onebot")
    assert (await dm.store.one("SELECT payload FROM automation_staging"))[0] is None
    after = await svc.automation_bridge.build_export_payload(now=dm.clock())
    assert after["owner_digest_context"]["generated"] and after["owner_digest_context"]["attempted"]
    assert "新星图" not in str(after)
    assert not svc.ai.calls
    await dm.deliver_once()
    assert await dm.delivery_status(first["id"]) == "sent"


@pytest.mark.parametrize("reason", ["manual", "expired", "corrupt", "binding", "link", "disabled"])
async def test_automation_digest_miss_uses_original_paid_path_once(dm, reason):
    item = _digest_item(body="http://invalid.local" if reason == "link" else "巡逻新闻。")
    assert (await _digest_ingest(dm, item))["applied"] == 1
    if reason in {"expired", "corrupt"}:
        change = "expires_at=0" if reason == "expired" else "payload=x'00'"
        async with dm.store.transaction():
            await dm.store.db.execute("UPDATE automation_staging SET " + change)
    elif reason == "disabled":
        dm.s.automation_bridge_enabled = False
    elif reason == "binding":
        dm.scope = "different-owner-scope"
    dm.service.ai.calls.clear()
    for _ in range(2):
        await dm.prepare_digest(automatic=reason != "manual")
    assert [c[0] for c in dm.service.ai.calls] == ["screen", "generate"]
    await dm.service.automation_bridge.prune(dm.clock() + 86400)
    assert not await dm.store.one("SELECT 1 FROM automation_staging")


async def test_offline_digest_preserves_binding_and_revocation_before_send(dm):
    await _digest_ingest(dm, _digest_item())
    dm.service.ai.calls.clear()
    result = await dm.prepare_digest(automatic=True)
    dm.s.owner_qq_id = "30300"
    await dm.expire_and_disable(revoked=True)
    await dm.deliver_once()
    assert not dm.service.ai.calls and not dm.service.sender.onebot.calls
    assert await dm.delivery_status(result["id"]) != "sent"


@pytest.mark.parametrize(
    "change",
    [
        {"day": "2026-02-30"},
        {"body": " "},
        {"body": "巡" * 451},
        {"daily_longnick": "心" * 81},
        {"id": "a/b"},
        {"created_at": "yesterday"},
        {"created_at": "2026-11-14T22:00"},
        {"receiver": "someone"},
    ],
)
async def test_automation_digest_closed_input(dm, change):
    with pytest.raises(Rejected, match="automation_inbox_invalid"):
        await _digest_ingest(dm, _digest_item(**change))
    assert not dm.service.ai.calls


async def test_digest_invalid_secrets_timing_and_screening_cannot_stage(dm):
    dm.service.ai.block_purpose = "source"
    result = await _digest_ingest(
        dm,
        _digest_item(body="SESSDATA=secret123"),
        _digest_item(id="secret", daily_longnick="to\u200bken=secret123"),
        _digest_item(id="late", day="2026-11-13"),
        _digest_item(id="future", created_at="2026-12-23T12:00:00+08:00"),
        _digest_item(id="blocked"),
    )
    assert result["rejected"] == 5
    assert [c[0] for c in dm.service.ai.calls] == ["screen"]
    assert not await dm.store.one("SELECT 1 FROM automation_staging")
