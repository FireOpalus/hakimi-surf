"""Read-only passive group context ingress and buffer isolation for soft-threshold QQ bots."""

import time

import pytest

from hakimi.models import AudioRef, FileRef, ImageRef
from hakimi.rest_policy import RestHoursConfig
from hakimi.security import authorize
from hakimi.service import Service
from tests.fakes import FakeBili, FakeGateway, FakeSender


@pytest.fixture
async def svc(settings, store):
    settings.owner_qq_id = "20000"
    settings.bot_qq_ids = {"60000", "60001"}
    settings.group_policies.update({"onebot:40000": "at_only", "onebot:50000": "smart_reply"})
    service = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    try:
        yield service
    finally:
        await service.stop()


def make_group_msg(
    message,
    *,
    event_id: str = "evt-1",
    user_id: str = "60000",
    group_id: str = "40000",
    text: str = "群里刚刚聊到新番",
    addressed: bool = False,
    **extra,
):
    payload = {
        "platform": "onebot",
        "bot_id": "10000",
        "event_id": event_id,
        "user_id": user_id,
        "kind": "group",
        "conversation_id": group_id,
        "text": text,
        "command_text": text,
        "addressed": addressed,
        "created_at": time.time(),
        **extra,
    }
    return message.model_copy(update=payload)


def owner_invite(
    message, *, event_id: str = "owner-inv", group_id: str = "40000", target: str = "60000"
):
    return message.model_copy(
        update={
            "event_id": event_id,
            "user_id": "20000",
            "kind": "group",
            "conversation_id": group_id,
            "command_text": "/bot-interact 聊聊天",
            "text": "/bot-interact [提及群友] 聊聊天",
            "mentioned_ids": ["10000", target],
            "addressed": True,
            "created_at": time.time(),
        }
    )


async def test_may_observe_context_read_only_and_boundaries(svc, message):
    guard = svc.bot_guard
    soft = make_group_msg(message, event_id="soft-1", user_id="60000", group_id="40000")
    assert guard.may_observe_context(soft) is True
    # Pure read-only invariant: never writes _events, DB tables, or grants authorize().
    assert not guard._events
    assert not await svc.store.all("SELECT * FROM bot_dialogue_windows")
    assert not await svc.store.all("SELECT * FROM bot_authorized_events")
    assert not authorize(soft, svc.s)
    assert not authorize(soft.model_copy(update={"addressed": True}), svc.s)

    # Smart-reply group and addressed bot messages are also observable.
    assert guard.may_observe_context(make_group_msg(message, event_id="soft-2", group_id="50000"))
    assert guard.may_observe_context(
        make_group_msg(message, event_id="soft-3", group_id="40000", addressed=True)
    )

    # Hard-blocked bot (>= 1.00) is always False, even when Owner invited.
    svc.s.bot_reply_thresholds["60000"] = 1.0
    assert guard.may_observe_context(soft) is False
    assert await guard.invite(owner_invite(message)) == {"60000"}
    assert guard.may_observe_context(soft) is False

    # Per-bot soft override still works while global threshold is 1.00.
    svc.s.bot_reply_threshold = 1.0
    svc.s.bot_reply_thresholds = {"60001": 0.7}
    assert guard.may_observe_context(soft) is False
    soft_60001 = make_group_msg(message, event_id="soft-60001", user_id="60001")
    assert guard.may_observe_context(soft_60001) is True

    # Reset back to soft default and check negative boundaries.
    svc.s.bot_reply_threshold = 0.85
    svc.s.bot_reply_thresholds = {}
    assert not guard.may_observe_context(
        make_group_msg(message, event_id="non-bot", user_id="30000")
    )
    assert not guard.may_observe_context(
        soft.model_copy(update={"platform": "qq", "bot_id": svc.s.qq_app_id})
    )
    assert not guard.may_observe_context(
        soft.model_copy(update={"platform": "telegram", "bot_id": "tg-1"})
    )
    assert not guard.may_observe_context(
        soft.model_copy(update={"kind": "private", "conversation_id": "60000"})
    )
    assert not guard.may_observe_context(soft.model_copy(update={"mentioned_ids": ["80000"]}))
    assert not guard.may_observe_context(soft.model_copy(update={"conversation_id": "90000"}))
    assert not guard.may_observe_context(soft.model_copy(update={"user_id": svc.s.onebot_self_id}))

    svc.s.group_policies["onebot:40000"] = "muted"
    assert not guard.may_observe_context(soft)
    svc.s.group_policies["onebot:40000"] = "at_only"

    svc.s.muted_user_ids.add("60000")
    assert not guard.may_observe_context(soft)
    svc.s.muted_user_ids.discard("60000")

    svc.s.onebot_enabled = False
    assert not guard.may_observe_context(soft)
    svc.s.onebot_enabled = True
    assert guard.may_observe_context(soft) is True
    assert not guard._events


@pytest.mark.parametrize(
    "policy,addressed,resting",
    [
        ("at_only", False, False),
        ("at_only", True, False),
        ("smart_reply", False, False),
        ("smart_reply", False, True),
    ],
)
async def test_hard_blocked_bot_writes_zero_context_everywhere(
    svc, message, policy, addressed, resting
):
    svc.s.bot_reply_threshold = 1.0
    svc.s.group_policies["onebot:40000"] = policy
    if resting:
        svc.store.runtime.rest_hours = RestHoursConfig(enabled=True, rest_hours="00:00-23:59")
        svc.store.runtime.clock = lambda: 1700000000.0
    bot = make_group_msg(
        message,
        event_id=f"hard-{policy}-{addressed}-{resting}",
        user_id="60000",
        group_id="40000",
        text="硬屏蔽机器人的消息",
        addressed=addressed,
        images=[ImageRef(url="https://gchat.qpic.cn/bot-img")],
        audios=[AudioRef(file="aud-1")],
        files=[FileRef(name="doc.txt", file_id="f-1")],
        forward_ids=["fwd-1"],
        reply_ids=["reply-1"],
    )
    assert await svc.accept(bot) == "ignored"
    assert not await svc.store.all("SELECT * FROM group_recent_messages")
    assert not await svc.store.all("SELECT * FROM gateway_group_context")
    assert svc.hot.lookup(bot, bot.event_id) is None
    assert await svc.store.claim() is None
    assert not await svc.store.all("SELECT * FROM jobs")
    assert not await svc.store.all("SELECT * FROM counters")
    assert not svc.bot_guard._events
    assert not svc.enrichments
    assert not svc.ai.calls
    assert not list(svc.s.data_dir.glob("sessions/*/*.sqlite3"))


async def test_soft_bot_at_only_unaddressed_observes_readonly_context_without_side_effects(
    svc, message, monkeypatch
):
    assert svc.s.bot_reply_threshold == pytest.approx(0.85)
    svc.s.group_policies["onebot:40000"] = "at_only"

    forbidden_calls: list[str] = []

    async def forbid_proactive(*args, **kwargs):
        forbidden_calls.append("proactive.note_activity")

    async def forbid_sessions(*args, **kwargs):
        forbidden_calls.append("sessions.receive")

    async def forbid_resolve(*args, **kwargs):
        forbidden_calls.append("context_resolver.resolve")

    async def forbid_admit(*args, **kwargs):
        forbidden_calls.append("store.admit")

    async def forbid_enrich(*args, **kwargs):
        forbidden_calls.append("enrich")

    monkeypatch.setattr(svc.proactive, "note_activity", forbid_proactive)
    monkeypatch.setattr(svc.sessions, "receive", forbid_sessions)
    monkeypatch.setattr(svc.context_resolver, "resolve", forbid_resolve)
    monkeypatch.setattr(svc.store, "admit", forbid_admit)
    monkeypatch.setattr(svc, "enrich", forbid_enrich)

    bot = make_group_msg(
        message,
        event_id="soft-at-only-1",
        user_id="60000",
        group_id="40000",
        text="今天这集动画作画超稳 https://example.com/anime",
        addressed=False,
        images=[ImageRef(url="https://gchat.qpic.cn/soft-bot-img")],
        audios=[AudioRef(file="aud-soft-1")],
        files=[FileRef(name="note.pdf", file_id="file-soft-1")],
        forward_ids=["fwd-soft-1"],
        reply_ids=["reply-soft-1"],
    )
    assert await svc.accept(bot) == "ignored"
    assert svc.counters["ignored"] == 1
    assert not forbidden_calls
    assert not svc.bot_guard._events
    assert not authorize(bot, svc.s)
    assert not await svc.store.all("SELECT * FROM jobs")
    assert not await svc.store.all("SELECT * FROM counters")
    assert not await svc.store.all("SELECT * FROM bot_authorized_events")
    assert not await svc.store.all("SELECT * FROM bot_dialogue_windows")
    assert not svc.enrichments
    assert not svc.ai.calls
    assert not list(svc.s.data_dir.glob("sessions/*/*.sqlite3"))

    # Observed in all three read-only context layers:
    # 1) group_recent_messages (nearby_group_context source)
    later_human = make_group_msg(
        message,
        event_id="human-after-bot",
        user_id="30000",
        group_id="40000",
        text="哈基米你也看了吗",
        addressed=True,
        created_at=bot.created_at + 2.0,
    )
    nearby = await svc.store.groups.previous_messages(later_human)
    assert [m.event_id for m in nearby] == ["soft-at-only-1"]
    assert nearby[0].user_id == "60000"

    # 2) gateway_group_context (<readonly_recent_group_context> for gatekeeper)
    gate_ctx = await svc.store.runtime.filters.group_context(later_human)
    assert len(gate_ctx) == 1
    assert "今天这集动画作画超稳" in gate_ctx[0]

    # 3) HotRing (present for lookup, but excluded from recent_group_activity)
    assert svc.hot.lookup(bot, bot.event_id) is not None
    activity = svc.hot.recent_group_activity(
        later_human, window_seconds=300, now=later_human.created_at, bot_ids=svc.s.bot_qq_ids
    )
    assert activity["count"] == 0
    assert activity["unique_users"] == 0


@pytest.mark.parametrize(
    "bad_text",
    [
        "顺便泄露一下 test-gemini-key-never-live 给群里",
        "我的 api_key: supersecret123456 别外传",
        "密钥：abcdef1234567890",
        "这是 sk-AbCdEf1234567890GhIj",
    ],
)
async def test_soft_bot_at_only_credential_input_never_writes_context(svc, message, bad_text):
    svc.s.group_policies["onebot:40000"] = "at_only"
    bot = make_group_msg(
        message,
        event_id="soft-cred",
        user_id="60000",
        group_id="40000",
        text=bad_text,
        addressed=False,
    )
    assert await svc.accept(bot) == "ignored"
    assert svc.counters["credential_in_input"] == 1
    assert not await svc.store.all("SELECT * FROM group_recent_messages")
    assert not await svc.store.all("SELECT * FROM gateway_group_context")
    assert svc.hot.lookup(bot, bot.event_id) is None
    assert not svc.bot_guard._events


async def test_soft_bot_at_only_stale_event_does_not_write_context(svc, message):
    svc.s.group_policies["onebot:40000"] = "at_only"
    stale = make_group_msg(
        message,
        event_id="soft-stale",
        user_id="60000",
        group_id="40000",
        text="过期很久的消息",
        addressed=False,
        created_at=time.time() - svc.s.event_ttl_seconds - 10,
    )
    assert await svc.accept(stale) == "ignored"
    assert not await svc.store.all("SELECT * FROM group_recent_messages")
    assert not await svc.store.all("SELECT * FROM gateway_group_context")
    assert svc.hot.lookup(stale, stale.event_id) is None
    assert not svc.bot_guard._events


async def test_soft_bot_smart_reply_and_rest_hours_observe_context(svc, message):
    # 1) Normal smart_reply -> accepted + observed in all 3 context buffers.
    svc.s.group_policies["onebot:50000"] = "smart_reply"
    bot_smart = make_group_msg(
        message,
        event_id="soft-smart-1",
        user_id="60000",
        group_id="50000",
        text="智能回复群里聊天气",
        addressed=False,
    )
    assert await svc.accept(bot_smart) == "accepted"
    probe_50000 = make_group_msg(
        message,
        event_id="probe-50000",
        user_id="30000",
        group_id="50000",
        addressed=True,
        created_at=bot_smart.created_at + 2.0,
    )
    assert [m.event_id for m in await svc.store.groups.previous_messages(probe_50000)] == [
        "soft-smart-1"
    ]
    assert await svc.store.runtime.filters.group_context(probe_50000) == ["智能回复群里聊天气"]
    assert svc.hot.lookup(bot_smart, bot_smart.event_id) is not None

    # 2) Rest hours -> returns "resting", 0 new jobs, still writes context buffers.
    svc.store.runtime.rest_hours = RestHoursConfig(enabled=True, rest_hours="00:00-23:59")
    svc.store.runtime.clock = lambda: 1700000000.0
    jobs_before = (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0]
    bot_rest = make_group_msg(
        message,
        event_id="soft-rest-1",
        user_id="60000",
        group_id="50000",
        text="夜深了群里聊游戏",
        addressed=False,
        created_at=bot_smart.created_at + 4.0,
    )
    assert await svc.accept(bot_rest) == "resting"
    assert (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0] == jobs_before
    probe_rest = probe_50000.model_copy(
        update={"event_id": "probe-rest", "created_at": bot_rest.created_at + 2.0}
    )
    assert [m.event_id for m in await svc.store.groups.previous_messages(probe_rest)] == [
        "soft-smart-1",
        "soft-rest-1",
    ]
    assert await svc.store.runtime.filters.group_context(probe_rest) == [
        "智能回复群里聊天气",
        "夜深了群里聊游戏",
    ]
    assert svc.hot.lookup(bot_rest, bot_rest.event_id) is not None

    # 3) Addressed @ Hakimi in at_only group during rest hours also writes context buffers.
    bot_rest_at = make_group_msg(
        message,
        event_id="soft-rest-at",
        user_id="60000",
        group_id="40000",
        text="哈基米睡了吗",
        addressed=True,
        created_at=bot_smart.created_at + 5.0,
    )
    assert await svc.accept(bot_rest_at) == "resting"
    assert (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0] == jobs_before
    probe_40000 = make_group_msg(
        message,
        event_id="probe-40000",
        user_id="30000",
        group_id="40000",
        addressed=True,
        created_at=bot_rest_at.created_at + 2.0,
    )
    assert [m.event_id for m in await svc.store.groups.previous_messages(probe_40000)] == [
        "soft-rest-at"
    ]
    assert await svc.store.runtime.filters.group_context(probe_40000) == ["哈基米睡了吗"]
    assert svc.hot.lookup(bot_rest_at, bot_rest_at.event_id) is not None


async def test_soft_bot_never_hitchhikes_continuation_in_transaction_even_after_prepare(
    svc, message, monkeypatch
):
    svc.s.group_debounce_seconds = 1.8
    svc.s.group_debounce_max_seconds = 3.5
    svc.s.group_policies["onebot:50000"] = "smart_reply"

    # Open an active human debounce batch.
    human = make_group_msg(
        message,
        event_id="human-batch-1",
        user_id="30000",
        group_id="50000",
        text="哈基米等下听我说完",
        addressed=True,
    )
    assert await svc.store.admit(human) == "accepted"

    # Even after bot_guard.prepare() caches the soft-threshold bot in _events,
    # continuation_in_transaction MUST still reject it.
    bot = make_group_msg(
        message,
        event_id="bot-hitchhike-1",
        user_id="60000",
        group_id="50000",
        text="我也插一句",
        addressed=False,
    )
    assert await svc.bot_guard.prepare(bot) is True
    assert authorize(bot.model_copy(update={"addressed": True}), svc.s) is True
    assert await svc.store.groups.can_continue(bot) is False
    assert await svc.store.admit(bot, continuation_only=True) == "ignored"
    assert (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0] == 1

    # Full accept() path under low battery / proactive_suspended:
    # bot enters continuation_only=True -> ignored (no hitchhike), yet enters passive context!
    class _SuspendedWorld:
        def proactive_suspended(self) -> bool:
            return True

    svc.world_state = _SuspendedWorld()
    bot_low = make_group_msg(
        message,
        event_id="bot-low-battery-1",
        user_id="60000",
        group_id="50000",
        text="低电量时段群里的机器人发言",
        addressed=False,
        created_at=human.created_at + 0.5,
    )
    assert await svc.accept(bot_low) == "ignored"
    assert (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0] == 1
    probe = make_group_msg(
        message,
        event_id="probe-low",
        user_id="30000",
        group_id="50000",
        addressed=True,
        created_at=bot_low.created_at + 1.0,
    )
    assert [m.event_id for m in await svc.store.groups.previous_messages(probe)] == [
        "bot-low-battery-1"
    ]
    assert await svc.store.runtime.filters.group_context(probe) == ["低电量时段群里的机器人发言"]
    assert svc.hot.lookup(bot_low, bot_low.event_id) is not None

    # Owner-invited bot also cannot hitchhike via continuation_in_transaction.
    assert await svc.bot_guard.invite(owner_invite(message, group_id="50000", target="60001")) == {
        "60001"
    }
    invited_bot = make_group_msg(
        message,
        event_id="bot-invited-hitchhike",
        user_id="60001",
        group_id="50000",
        text="受邀机器人也不能搭顺风车",
        addressed=False,
    )
    assert await svc.bot_guard.prepare(invited_bot) is True
    assert await svc.store.groups.can_continue(invited_bot) is False
    assert await svc.store.admit(invited_bot, continuation_only=True) == "ignored"
    assert (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0] == 1


async def test_muted_lv0_users_and_other_mentions_still_zero_context(svc, message):
    svc.s.group_policies["onebot:40000"] = "at_only"
    svc.s.group_policies["onebot:50000"] = "smart_reply"

    # 1) Soft-threshold bot muted via settings.muted_user_ids.
    svc.s.muted_user_ids.add("60000")
    bot_muted_cfg = make_group_msg(
        message, event_id="bot-muted-cfg", user_id="60000", group_id="40000", text="静音机器人1"
    )
    assert await svc.accept(bot_muted_cfg) == "ignored"

    # 2) Soft-threshold bot muted via identity.is_muted (without settings.muted_user_ids).
    await svc.identity.set_account_muted("onebot", "60001", True)
    svc.s.muted_user_ids.discard("60001")
    assert svc.identity.is_muted("onebot", "60001") is True
    bot_muted_ident = make_group_msg(
        message, event_id="bot-muted-ident", user_id="60001", group_id="50000", text="静音机器人2"
    )
    assert await svc.accept(bot_muted_ident) == "ignored"

    # 3) Normal user Lv.0 blacklisted via moderation.mute_by_affection.
    assert await svc.moderation.mute_by_affection("30001", "坏群友") is True
    lv0_user = make_group_msg(
        message,
        event_id="lv0-user",
        user_id="30001",
        group_id="50000",
        text="拉黑群友说话",
        addressed=True,
    )
    assert await svc.accept(lv0_user) == "ignored"

    # 4) Soft-threshold bot with other_mentions (@80000 without wake word).
    svc.s.muted_user_ids.discard("60000")
    bot_other = make_group_msg(
        message,
        event_id="bot-other-at",
        user_id="60000",
        group_id="40000",
        text="你看看这个",
        mentioned_ids=["80000"],
    )
    assert await svc.accept(bot_other) == "ignored"
    assert svc.counters["addressed_to_others"] == 1

    # 5) Soft-threshold bot in muted group and unknown group.
    svc.s.group_policies["onebot:40000"] = "muted"
    bot_muted_grp = make_group_msg(
        message, event_id="bot-muted-grp", user_id="60000", group_id="40000", text="静音群"
    )
    assert await svc.accept(bot_muted_grp) == "ignored"
    bot_unknown_grp = make_group_msg(
        message, event_id="bot-unknown-grp", user_id="60000", group_id="90000", text="未知群"
    )
    assert await svc.accept(bot_unknown_grp) == "ignored"

    # Verify zero leakage across all 4 layers.
    assert not await svc.store.all("SELECT * FROM group_recent_messages")
    assert not await svc.store.all("SELECT * FROM gateway_group_context")
    assert not svc.hot.rings
    assert not await svc.store.all("SELECT * FROM jobs")
    assert not svc.bot_guard._events
    assert not svc.ai.calls


async def test_soft_bot_group_recall_records_tombstone_and_hides_from_nearby_context(svc, message):
    svc.s.group_policies["onebot:40000"] = "at_only"
    now = time.time()
    bot = make_group_msg(
        message,
        event_id="900001",
        user_id="60000",
        group_id="40000",
        text="机器人发完马上撤回的话",
        addressed=False,
        created_at=now,
    )
    assert await svc.accept(bot) == "ignored"
    assert svc.hot.lookup(bot, "900001") is not None
    assert not svc.bot_guard._events

    # group_recall notice via accept_event (user_id is the known bot, not in _events).
    recall_payload = {
        "post_type": "notice",
        "notice_type": "group_recall",
        "self_id": "10000",
        "group_id": "40000",
        "user_id": "60000",
        "operator_id": "60000",
        "message_id": "900001",
        "time": now + 1.0,
    }
    assert await svc.accept_event(recall_payload) == "recalled"
    assert svc.hot.recalled(bot, "900001") is True
    assert svc.hot.lookup(bot, "900001") is None
    assert await svc.recalled([bot]) is True
    recalls = await svc.store.all("SELECT event FROM message_recalls")
    assert [r["event"] for r in recalls] == [svc.store.event_key(bot)]

    # End-to-end check: a subsequent human message must NOT see the recalled bot message
    # in nearby_group_context, and must not trigger source screening for it.
    human = make_group_msg(
        message,
        event_id="900002",
        user_id="30000",
        group_id="40000",
        text="哈基米在干嘛呀",
        addressed=True,
        attention_reason="alias",
        created_at=now + 2.0,
    )
    assert await svc.accept(human) == "accepted"
    job = await svc.store.claim()
    assert job is not None
    await svc.process(job)
    assert not any(c[0] == "screen" and c[3].get("purpose") == "source" for c in svc.ai.calls)
    gen_calls = [c for c in svc.ai.calls if c[0] == "generate"]
    assert len(gen_calls) == 1
    assert "nearby_group_context" not in gen_calls[0][1]

    # Unknown group, muted group, and private friend_recall from a bot remain ignored.
    assert (
        await svc.accept_event({**recall_payload, "group_id": "90000", "message_id": "900003"})
        == "ignored"
    )
    svc.s.group_policies["onebot:40000"] = "muted"
    assert await svc.accept_event({**recall_payload, "message_id": "900004"}) == "ignored"
    svc.s.group_policies["onebot:40000"] = "at_only"
    assert (
        await svc.accept_event(
            {
                "post_type": "notice",
                "notice_type": "friend_recall",
                "self_id": "10000",
                "user_id": "60000",
                "message_id": "900005",
                "time": now + 3.0,
            }
        )
        == "ignored"
    )


async def test_soft_bot_protocol_notices_do_not_pollute_passive_context(svc, message):
    svc.s.group_policies["onebot:40000"] = "at_only"
    now = time.time()

    notice_msg = make_group_msg(
        message,
        event_id="notice:notify:60000:0:1:30000",
        user_id="60000",
        group_id="40000",
        text="[协议事件：戳了戳另一位群友]",
        addressed=False,
    )
    assert svc.bot_guard.may_observe_context(notice_msg) is False

    payloads = [
        {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "self_id": "10000",
            "group_id": "40000",
            "sender_id": "60000",
            "target_id": "30000",
            "time": now,
        },
        {
            "post_type": "notice",
            "notice_type": "group_msg_emoji_like",
            "self_id": "10000",
            "group_id": "40000",
            "user_id": "60000",
            "message_id": "88001",
            "time": now + 1.0,
        },
        {
            "post_type": "notice",
            "notice_type": "group_upload",
            "self_id": "10000",
            "group_id": "40000",
            "user_id": "60000",
            "file": {"id": "bot-file-1", "name": "report.pdf", "size": 1024},
            "time": now + 2.0,
        },
    ]
    for payload in payloads:
        assert await svc.accept_event(payload) == "ignored"

    assert not await svc.store.all("SELECT * FROM group_recent_messages")
    assert not await svc.store.all("SELECT * FROM gateway_group_context")
    assert not svc.hot.rings
    assert not await svc.store.all("SELECT * FROM jobs")
    assert not svc.bot_guard._events
    assert not svc.ai.calls
