import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from hakimi.file_reader import LoadedTextFile
from hakimi.models import FileRef
from hakimi.service import Service
from hakimi.session_scheduler import SessionScheduler
from tests.fakes import FakeBili, FakeGateway, FakeSender


@pytest.fixture
async def pipeline(settings, store):
    svc = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    yield svc
    await svc.stop()


async def test_private_receipt_precedes_debounce_and_llm(pipeline, message, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr("hakimi.store.time.time", lambda: clock[0])
    pipeline.s.group_debounce_seconds = 1.8
    pipeline.s.group_debounce_max_seconds = 3.5
    first = message.model_copy(update={"event_id": "1", "created_at": clock[0]})
    assert await pipeline.accept(first) == "accepted"
    assert (await pipeline.sessions.lookup_received(first, "1")).text == first.text
    assert not pipeline.ai.calls
    assert await pipeline.store.claim() is None
    clock[0] += 0.3
    second = first.model_copy(
        update={"event_id": "2", "text": "再补充一句", "created_at": clock[0]}
    )
    assert await pipeline.accept(second) == "accepted"
    clock[0] += 0.5
    assert await pipeline.store.claim() is None
    clock[0] += 0.2
    job = await pipeline.store.claim()
    assert len(job["batch_messages"]) == 2
    await pipeline.process(job)
    await pipeline.deliver_once()
    assert sum(c[0] == "generate" for c in pipeline.ai.calls) == 1
    history = (await pipeline.sessions.snapshot(first))["recent_messages"]
    assert [r["role"] for r in history] == ["user", "user", "assistant"]
    assert [r["text"] for r in history[:2]] == [first.text, second.text]


async def test_same_sender_busy_followup_merges_before_any_reply(pipeline, message, monkeypatch):
    first = message.model_copy(update={"event_id": "first"})
    await pipeline.accept(first)
    job = await pipeline.store.claim()
    entered, resume = asyncio.Event(), asyncio.Event()
    original = pipeline.ai.generate

    async def blocked(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(pipeline.ai, "generate", blocked)
    task = asyncio.create_task(pipeline.process(job))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await pipeline.accept(
            first.model_copy(update={"event_id": "later", "text": "补充截图说明"})
        )
        await asyncio.wait_for(task, 3)
        assert not await pipeline.store.claim_reply()
        pending = await pipeline.store.claim()
        assert len(pending["batch_messages"]) == 2
        resume.set()
        await pipeline.process(pending)
        calls = [c for c in pipeline.ai.calls if c[0] == "generate"]
        assert len(calls) == 1
        assert "补充截图说明" in calls[0][1]["current_message"]
        await pipeline.deliver_once()
        assert len(pipeline.sender.sent) == 1
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_named_session_locks_serialize_only_the_same_session():
    scheduler = SessionScheduler()
    first, other, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order = []

    async def work(key, label):
        async with scheduler.hold(key):
            order.append(label)
            if label == "first":
                first.set()
                await release.wait()
            if label == "other":
                other.set()

    tasks = [asyncio.create_task(work("group:1", "first"))]
    await first.wait()
    tasks.extend(
        [
            asyncio.create_task(work("group:1", "second")),
            asyncio.create_task(work("private:2", "other")),
        ]
    )
    await asyncio.wait_for(other.wait(), 2)
    assert order == ["first", "other"]
    release.set()
    await asyncio.gather(*tasks)
    assert order == ["first", "other", "second"] and scheduler.entries == {}


async def test_public_memory_bridge_is_owner_private_only(pipeline, message):
    original_send = pipeline.sender.send

    async def confirmed_send(*args, **kwargs):
        await original_send(*args, **kwargs)
        return {"message_id": 90001}

    pipeline.sender.send = confirmed_send
    group = message.model_copy(
        update={
            "kind": "group",
            "conversation_id": "40000",
            "user_id": "30000",
            "sender_nickname": "普通群友",
            "group_name": "测试群",
            "event_id": "g",
            "text": "今天聊猫猫",
        }
    )
    await pipeline.accept(group)
    await pipeline.process(await pipeline.store.claim())
    assert await pipeline.public_memory.recent_for(message) == []  # Not sent yet.
    assert await pipeline.deliver_once()
    rows = await pipeline.public_memory.recent_for(message)
    assert len(rows) == 1 and rows[0]["group_name"] == "测试群"
    assert await pipeline.public_memory.recent_for(group) == []
    friend = message.model_copy(update={"user_id": "30000", "conversation_id": "30000"})
    assert await pipeline.public_memory.recent_for(friend) == []
    owner_question = message.model_copy(update={"event_id": "private-question"})
    await pipeline.accept(owner_question)
    await pipeline.process(await pipeline.store.claim())
    latest = [c for c in pipeline.ai.calls if c[0] == "generate"][-1][1]
    assert latest["近期群聊巡逻记忆（只读背景）"][0]["speakers"][0]["qq"] == "30000"
    await pipeline.sessions.clear(group)
    assert await pipeline.public_memory.recent_for(message) == []


async def test_local_reply_lookup_never_crosses_private_or_group_sessions(pipeline, message):
    await pipeline.sessions.receive(
        message.model_copy(update={"event_id": "100", "text": "private-secret"})
    )
    group = message.model_copy(
        update={
            "kind": "group",
            "conversation_id": "40000",
            "event_id": "101",
            "reply_ids": ["100"],
        }
    )
    assert await pipeline.sessions.lookup_received(group, "100") is None
    assert await pipeline.accept(group) == "accepted"
    stored = await pipeline.sessions.lookup_received(group, "101")
    assert "private-secret" not in stored.text


@pytest.mark.parametrize("author", ["20000", "30000"])
async def test_quoting_bot_text_does_not_reopen_a_withdrawn_upload(
    pipeline, message, monkeypatch, author
):
    pipeline.s.group_policies["onebot:40000"] = "at_only"
    upload = message.model_copy(
        update={
            "kind": "group",
            "conversation_id": "40000",
            "event_id": "9",
            "user_id": author,
            "sender_nickname": "原作者",
            "text": "[文件：数据.csv]",
            "files": [FileRef(file_id="original", name="数据.csv")],
            "addressed": False,
        }
    )
    assert await pipeline.accept(upload) == "ignored"
    question = message.model_copy(
        update={
            "kind": "group",
            "conversation_id": "40000",
            "event_id": "10",
            "sender_nickname": "提问者",
            "text": "这份数据说了什么？",
            "reply_ids": ["9"],
        }
    )
    read = AsyncMock(return_value=LoadedTextFile("数据.csv", "sample", 6, 6, "utf-8", False))
    monkeypatch.setattr(pipeline.files, "read_one", read)
    assert await pipeline.accept(question) == "accepted"
    await pipeline.process(await pipeline.store.claim())
    generated = next(c[1] for c in pipeline.ai.calls if c[0] == "generate")
    assert generated["file_sources"][0]["sender"] == "原作者"
    assert generated["file_attachments"][0]["content"] == "sample"
    assert await pipeline.deliver_once()
    notice = {
        "post_type": "notice",
        "notice_type": "group_recall",
        "self_id": upload.bot_id,
        "group_id": upload.conversation_id,
        "operator_id": author,
        "user_id": author,
        "message_id": "9",
        "time": upload.created_at,
    }
    assert await pipeline.accept_event(notice) == "recalled"
    pipeline.ai.calls.clear()
    follow = question.model_copy(update={"event_id": "11", "text": "继续说", "reply_ids": ["1"]})
    assert await pipeline.accept(follow) == "accepted"
    expanded = pipeline.hot.lookup(follow, "11")
    assert pipeline.sender.sent[0][1] in expanded.text and not expanded.files
    assert not await pipeline._collect_owner_turn_attachment_refs(expanded, [expanded])
    await pipeline.process(await pipeline.store.claim())
    generated = next(c[1] for c in pipeline.ai.calls if c[0] == "generate")
    assert not generated.get("file_attachments") and read.await_count == 1


async def test_bot_receipt_drops_inherited_media_on_write_and_legacy_lookup(pipeline, message):
    # A pre-upgrade bot receipt could inherit a forwarded file relabelled as an Owner quote.
    inherited = {
        "files": [
            FileRef(name="旧.csv", file_id="old", sender_id=message.user_id, origin="引用消息")
        ],
        "video_ids": ["BV1xx411c7mD"],
        "short_urls": ["https://b23.tv/example"],
        "card_urls": ["https://example.org/article"],
    }
    target = message.model_copy(update=inherited)
    sessions = pipeline.sessions
    assert await sessions.receive_outgoing(target, "17", "只有文字", expected_epoch=0)
    event = pipeline.store.event_key(message.model_copy(update={"event_id": "17"}))
    async with sessions.database(message) as (db, key):
        aad = key + ":incoming:" + event
        async with db.execute(
            "SELECT payload FROM received_messages WHERE event=?", (event,)
        ) as cur:
            raw = pipeline.store.vault.open(aad, (await cur.fetchone())[0])
        assert not any(raw.get(field) for field in inherited)
        # Recreate the old encrypted receipt without changing its state or identity.
        raw.update(target.model_dump(include=set(inherited)))
        await db.execute(
            "UPDATE received_messages SET payload=? WHERE event=?",
            (pipeline.store.vault.seal(aad, raw), event),
        )
    reply = message.model_copy(update={"event_id": "18", "reply_ids": ["17"]})
    expanded = await pipeline.context_resolver.resolve(reply)
    assert "只有文字" in expanded.text and not any(getattr(expanded, f) for f in inherited)
    assert not await pipeline._collect_owner_turn_attachment_refs(expanded, [expanded])


async def test_onebot_can_still_supply_a_real_bot_attachment(pipeline, message, monkeypatch):
    reply = message.model_copy(update={"reply_ids": ["19"]})
    get = AsyncMock(
        return_value={
            "message_id": 19,
            "message_type": "private",
            "target_id": message.conversation_id,
            "sender": {"user_id": message.bot_id, "nickname": "机器人"},
            "message": [{"type": "file", "data": {"file_id": "real", "name": "实际.csv"}}],
        }
    )
    monkeypatch.setattr(pipeline.context_resolver, "_rpc", get)
    expanded = await pipeline.context_resolver.resolve(reply)
    get.assert_awaited_once_with("get_msg", {"message_id": 19})
    assert [(f.file_id, f.sender_id) for f in expanded.files] == [("real", message.bot_id)]
    assert not await pipeline._collect_owner_turn_attachment_refs(expanded, [expanded])


async def test_file_labels_do_not_infer_authorship_from_an_old_quote(pipeline, message):
    legacy = message.model_copy(
        update={"sender_nickname": "提问者", "reply_ids": ["9"], "context_expanded": True}
    )
    refs = [
        FileRef(file_id="direct", origin="当前消息"),
        FileRef(file_id="old", sender_nickname="旧版误标", origin="引用消息"),
        FileRef(file_id="forward", sender_nickname="转发作者", origin="转发记录（作者声明）"),
    ]
    _, sources = await pipeline.files.load_for_turn(
        legacy, [(ref, legacy, "本批消息") for ref in refs], limit=0
    )
    assert [source["sender"] for source in sources] == [
        "提问者",
        "引用消息（作者未核实）",
        "转发记录（作者未核实）",
    ]
    assert "作者声明" in sources[-1]["origin"]
