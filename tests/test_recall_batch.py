import asyncio
import sqlite3
import time
from unittest.mock import AsyncMock

import pytest

from hakimi.file_reader import LoadedTextFile
from hakimi.hot_ring import HotRing
from hakimi.message_context import MessageContextResolver
from hakimi.models import AudioRef, FileRef, ImageRef, Message
from hakimi.service import Service
from hakimi.session_manager import SessionManager
from tests.fakes import FakeBili, FakeGateway, FakeSender


class _CountingLock:
    def __init__(self, inner: asyncio.Lock) -> None:
        self._inner = inner
        self.acquisitions = 0

    async def __aenter__(self):
        self.acquisitions += 1
        return await self._inner.__aenter__()

    async def __aexit__(self, exc_type, exc, tb):
        return await self._inner.__aexit__(exc_type, exc, tb)


def _instrument_store(store, monkeypatch):
    lock = _CountingLock(store.lock)
    monkeypatch.setattr(store, "lock", lock)
    queries: list[tuple[str, tuple]] = []
    orig_one = store.one

    async def _spy_one(sql: str, args: tuple = ()):
        queries.append((sql, args))
        return await orig_one(sql, args)

    monkeypatch.setattr(store, "one", _spy_one)
    return lock, queries


def _group_msg(
    message: Message,
    event_id: str,
    *,
    reply_ids: list[str] | None = None,
    conversation_id: str = "40000",
    user_id: str = "30000",
) -> Message:
    return message.model_copy(
        update={
            "event_id": event_id,
            "kind": "group",
            "conversation_id": conversation_id,
            "user_id": user_id,
            "reply_ids": list(reply_ids or []),
        }
    )


async def _insert_recall(store, msg: Message, ref: str | None = None) -> str:
    target = msg if ref is None else msg.model_copy(update={"event_id": ref})
    event = store.event_key(target)
    async with store.transaction():
        await store.db.execute(
            "INSERT OR REPLACE INTO message_recalls VALUES (?,?)",
            (event, time.time()),
        )
    return event


@pytest.fixture
async def service(settings, store):
    svc = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    try:
        yield svc
    finally:
        await svc.stop()


def _notice(group, event_id, now):
    return {
        "post_type": "notice",
        "notice_type": "group_recall",
        "self_id": group.bot_id,
        "group_id": group.conversation_id,
        "operator_id": group.user_id,
        "user_id": group.user_id,
        "message_id": event_id,
        "time": now,
    }


@pytest.mark.parametrize("path", ["direct", "cached", "remote"])
async def test_inline_forward_never_promotes_media_to_owner(service, message, path, monkeypatch):
    payload = {
        "post_type": "message",
        "message_type": "group",
        "self_id": 10000,
        "user_id": 20000,
        "group_id": 40000,
        "message_id": 10,
        "time": time.time(),
        "message": [
            {"type": "at", "data": {"qq": "10000"}},
            {"type": "file", "data": {"file_id": "own", "name": "mine.csv"}},
            {
                "type": "node",
                "data": {
                    "user_id": "20000",  # Anyone can claim to be the owner in a node.
                    "content": [
                        {"type": "file", "data": {"file_id": "other", "name": "other.csv"}},
                        {"type": "image", "data": {"file": "photo"}},
                        {"type": "record", "data": {"file": "voice.amr"}},
                    ],
                },
            },
            {"type": "text", "data": {"text": "查看附件"}},
        ],
    }
    if path == "remote":
        service.context_resolver.transport = AsyncMock()
        service.context_resolver.transport.call.return_value = payload
    else:
        assert await service.accept_event(payload) == "accepted"
    current = _group_msg(message, "10", user_id="20000")
    if path != "direct":
        current = current.model_copy(update={"event_id": "11", "reply_ids": ["10"]})
        assert await service.accept(current) == "accepted"
    resolved = service.hot.lookup(current, current.event_id)
    assert resolved.files[0].sender_id == "20000"
    for ref in [resolved.files[1], resolved.images[0], resolved.audios[0]]:
        assert ref.origin == "转发记录（作者声明）" and not ref.sender_id
    refs = await service._collect_owner_turn_attachment_refs(resolved, [resolved])
    assert [ref.identity for _, ref in refs] == ["own"]
    for loader, collect in (
        (service.images, service.message_images),
        (service.audios, service.message_audios),
    ):
        monkeypatch.setattr(loader, "load_results", AsyncMock(return_value=[None]))
        _, sources, *_ = await collect(resolved, [resolved], [])
        assert sources[0]["sender"] == "转发记录（作者未核实）"


@pytest.mark.parametrize("source", ["stranger", "owner", "forward", "legacy", "admin"])
async def test_nested_reference_preserves_real_attachment_author(
    service, settings, message, source, monkeypatch
):
    settings.group_policies["onebot:40000"] = "at_only"
    author = "30000" if source in {"stranger", "admin"} else "20000"
    if source == "admin":
        # An older OneBot administrator is not the bound persona owner.
        settings.onebot_owner_ids.add(author)
    first = _group_msg(message, "9", user_id=author).model_copy(
        update={
            "text": "原始材料",
            "addressed": False,
            "sender_nickname": "原作者",
            "files": [FileRef(file_id="data", name="sample.csv")],
            "images": [ImageRef(file="photo")],
            "audios": [AudioRef(file="voice")],
        }
    )
    if source == "forward":
        # A forward node can name the Owner as its author. This is not proof.
        first = first.model_copy(
            update={
                "context_expanded": True,
                **{
                    field: [
                        ref.model_copy(
                            update={"sender_id": author, "origin": "转发记录（作者声明）"}
                        )
                        for ref in getattr(first, field)
                    ]
                    for field in ("files", "images", "audios")
                },
            }
        )
    assert await service.accept(first) == "ignored"
    second = _group_msg(message, "10", user_id="20000", reply_ids=["9"]).model_copy(
        update={"text": "中间回复", "addressed": False}
    )
    assert await service.accept(second) == "ignored"
    if source == "legacy":
        # An older cache could have replaced a forward's sender with the
        # quoting author's ID. Keep direct media but distrust such quotes.
        old = service.hot.lookup(second, "10").model_copy(update={"context_reply_ids": None})
        assert not await service._collect_owner_turn_attachment_refs(old, [old])
        service.hot = HotRing()
        service.hot.observe(old)
    last = _group_msg(message, "11", user_id="20000", reply_ids=["10"]).model_copy(
        update={"text": "继续讨论", "addressed": True}
    )
    assert await service.accept(last) == "accepted"
    current = service.hot.lookup(last, "11")
    for ref in [current.files[0], current.images[0], current.audios[0]]:
        assert ref.sender_id == ("" if source == "legacy" else author)
        assert ref.origin == ("转发记录（作者声明）" if source == "forward" else "引用消息")
        if source in {"stranger", "owner"}:
            assert ref.sender_nickname == "原作者"
    refs = await service._collect_owner_turn_attachment_refs(current, [current])
    assert [ref.identity for _, ref in refs] == (["data", "photo"] if source == "owner" else [])
    for loader, collect in (
        (service.images, service.message_images),
        (service.audios, service.message_audios),
    ):
        monkeypatch.setattr(loader, "load_results", AsyncMock(return_value=[None]))
        _, sources, *_ = await collect(current, [current], [])
        expected = {"legacy": "引用消息（作者未核实）", "forward": "转发记录（作者未核实）"}
        assert sources[0]["sender"] == expected.get(source, f"原作者(QQ:{author})")


@pytest.mark.parametrize(
    "case",
    [
        "withdrawn",
        "missing",
        "nested_missing",
        "legacy",
        "deep",
        "empty",
        "overflow",
        "empty_reply",
        "empty_node",
        "nested_forward",
        "broken_file",
        "direct_file",
        "direct_node",
        "direct_reply",
    ],
)
async def test_incomplete_quote_never_substitutes_a_recent_file(
    service, store, message, monkeypatch, case
):
    service.s.group_policies["onebot:40000"] = "at_only"
    owner = _group_msg(message, "8", user_id="20000").model_copy(update={"addressed": False})
    old = owner.model_copy(update={"files": [FileRef(file_id="old", name="old.csv")]})
    assert await service.accept(old) == "ignored"
    source = _group_msg(message, "9").model_copy(
        update={
            "addressed": False,
            "text": "撤回的材料",
            "files": [FileRef(file_id="withdrawn", name="withdrawn.csv")],
        }
    )
    target = owner.model_copy(
        update={
            "event_id": "10",
            "reply_ids": ["9"],
            "text": "我发的这一份",
            "files": [FileRef(file_id="target", name="target.csv")],
        }
    )
    if case == "withdrawn":
        assert await service.accept(source) == "ignored"
        assert await service.accept(target) == "ignored"
        assert await service.accept_event(_notice(source, "9", time.time())) == "recalled"
    elif case == "legacy":
        # The old aggregate cannot establish the origins of either of these files.
        legacy = target.model_copy(
            update={
                "context_expanded": True,
                "text": '旧回复\n[引用 群友 的消息: "中间\n[引用 群友 的消息: 撤回的材料]"]',
                "files": [
                    FileRef(file_id="unknown", name="unknown.csv"),
                    FileRef(
                        file_id="mixed", name="mixed.csv", origin="引用消息", sender_id="20000"
                    ),
                ],
            }
        )
        await service.sessions.receive(legacy)
    elif case == "nested_missing":
        assert await service.accept(target.model_copy(update={"files": []})) == "ignored"
    references = {"reply_ids": ["10"]}
    expected_status = "reply_unavailable"
    if case == "deep":
        references = {"reply_ids": ["80"]}
        expected_status = "truncated"
        wire = AsyncMock()

        def ancestor(action, params):
            assert action == "get_msg"
            event = params["message_id"]
            return {
                "message_id": event,
                "message_type": "group",
                "group_id": 40000,
                "sender": {"user_id": 20000},
                "message": [{"type": "reply", "data": {"id": str(event - 1)}}],
            }

        wire.call.side_effect = ancestor
        service.context_resolver.transport = wire
    elif case == "empty_reply":
        wire = AsyncMock()
        wire.call.return_value = {
            "message_id": 10,
            "message_type": "group",
            "group_id": 40000,
            "sender": {"user_id": 20000},
            "message": [],
        }
        service.context_resolver.transport = wire
    elif case in {"empty", "overflow", "empty_node", "nested_forward", "broken_file"}:
        references = {"forward_ids": ["bundle"]}
        expected_status = "forward_unavailable" if case in {"empty", "empty_node"} else "truncated"
        nodes = []
        if case == "overflow":
            nodes = [{"content": [{"type": "text", "data": {"text": "附件见后文"}}]}] * 40
            nodes.append({"content": [{"type": "file", "data": {"file_id": "target"}}]})
        elif case == "empty_node":
            nodes = [{"content": []}]
        elif case == "nested_forward":
            nodes = [{"content": [{"type": "forward", "data": {"id": "more"}}]}]
        elif case == "broken_file":
            nodes = [{"content": [{"type": "file", "data": {"name": "target.csv"}}]}]
        wire = AsyncMock()
        wire.call.return_value = {"messages": nodes}
        service.context_resolver.transport = wire
    current = owner.model_copy(
        update={
            "event_id": "11",
            "text": "请把引用的文件交给助手",
            **references,
            "addressed": True,
        }
    )
    if case.startswith("direct_"):
        expected_status = "truncated"
        segment = {
            "direct_file": {"type": "file", "data": {"name": "missing.csv"}},
            "direct_node": {"type": "node", "data": {"content": []}},
            "direct_reply": {"type": "reply", "data": {}},
        }[case]
        assert (
            await service.accept_event(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 10000,
                    "user_id": 20000,
                    "group_id": 40000,
                    "message_id": 11,
                    "time": time.time(),
                    "message": [
                        {"type": "at", "data": {"qq": "10000"}},
                        segment,
                        {"type": "text", "data": {"text": current.text}},
                    ],
                }
            )
            == "accepted"
        )
    else:
        assert await service.accept(current) == "accepted"
    resolved = service.hot.lookup(current, "11")
    assert expected_status in resolved.context_status
    if case == "deep":
        assert wire.call.await_count == 6
    if case == "nested_forward":
        wire.call.assert_awaited_once_with("get_forward_msg", {"id": "bundle"})
    assert "撤回的材料" not in resolved.text
    expected = ["target"] if case == "withdrawn" else []
    assert [ref.identity for ref in resolved.files] == expected
    if expected:
        assert "我发的这一份" in resolved.text and resolved.quoted_event_ids == ("10",)
        assert resolved.files[0].origin == "引用消息" and resolved.files[0].sender_id == "20000"
    refs = await service._collect_owner_turn_attachment_refs(resolved, [resolved])
    assert [ref.identity for _, ref in refs] == expected
    read = AsyncMock(return_value=LoadedTextFile("target.csv", "sample", 6, 6, "utf-8", False))
    monkeypatch.setattr(service.files, "read_one", read)
    await service.process(await store.claim())
    assert [call.args[0].identity for call in read.await_args_list] == expected
    generated = next(c[1] for c in service.ai.calls if c[0] == "generate")
    assert [f["filename"] for f in generated.get("file_attachments", [])] == [
        f"{name}.csv" for name in expected
    ]
    assert "撤回的材料" not in str(service.ai.calls)


@pytest.mark.parametrize(
    "direct, inline",
    [("", False), ("[转发内容]", False), ("", True), ("[转发内容] 见下\n[引用 示例]", True)],
)
async def test_legacy_inline_forward_does_not_grant_owner_file_access(
    service, message, direct, inline
):
    # Before inline nodes were tagged, the parser attributed their files to
    # the outer sender. Only generated markers are absent from command_text.
    header = "[转发内容]\n" if inline else ""
    original = _group_msg(message, "20", user_id="20000").model_copy(
        update={
            "text": f"{direct}\n{header}[文件:report.csv]",
            "command_text": direct,
            "context_expanded": True,
            "files": [
                FileRef(file_id="quoted", name="report.csv", origin="当前消息", sender_id="20000")
            ],
        }
    )
    await service.sessions.receive(original)
    current = _group_msg(message, "21", reply_ids=["20"], user_id="20000").model_copy(
        update={"text": "请让双手核对引用附件"}
    )
    assert await service.accept(current) == "accepted"
    resolved = service.hot.lookup(current, "21")
    refs = await service._collect_owner_turn_attachment_refs(resolved, [resolved])
    assert [ref.file_id for _, ref in refs] == ([] if inline else ["quoted"])


@pytest.mark.parametrize("origin", ["cached_chain", "cached_upload", "get_msg"])
async def test_direct_recall_during_lookup_never_returns_the_cached_attachment(
    service, store, message, monkeypatch, origin
):
    original = _group_msg(
        message, "10", reply_ids=["9"] if origin == "cached_chain" else []
    ).model_copy(
        update={
            "text": "撤回的原文",
            "context_reply_ids": [],
            "context_expanded": True,
            "files": [FileRef(file_id="removed", origin="当前消息", sender_id="30000")],
        }
    )

    async def lookup(*_):
        if origin == "get_msg":
            return None
        await _insert_recall(store, original)
        return original

    async def remote(action, params):
        assert action == "get_msg" and params == {"message_id": 10}
        await _insert_recall(store, original)
        return {
            "message_type": "group",
            "message_id": 10,
            "group_id": 40000,
            "sender": {"user_id": 30000},
            "message": [{"type": "text", "data": {"text": original.text}}],
        }

    monkeypatch.setattr(service.sessions, "lookup_received", lookup)
    wire = AsyncMock()
    wire.call.side_effect = remote
    service.context_resolver.transport = wire
    current = _group_msg(message, "11", reply_ids=["10"])
    resolved = await service.context_resolver.resolve(current)
    assert resolved.context_status == ["reply_unavailable"]
    assert not resolved.files and "撤回的原文" not in resolved.text
    assert await service.recalled([resolved])
    assert wire.call.await_count == int(origin == "get_msg")


async def test_recall_after_expansion_prevents_link_prefetch(service, store, message, monkeypatch):
    preview = AsyncMock(return_value=[])
    monkeypatch.setattr("hakimi.service.preview_links", preview)
    current = _group_msg(message, "11", reply_ids=["10"]).model_copy(
        update={"text": "引用 https://example.invalid/withdrawn", "context_expanded": True}
    )
    await _insert_recall(store, current, "10")
    assert await service.enrich(current) == []
    preview.assert_not_awaited()


@pytest.mark.parametrize("withdrawn", ["10", "99"])
async def test_recall_interrupts_only_the_matching_active_prefetch(
    service, message, monkeypatch, withdrawn
):
    service.s.group_policies["onebot:40000"] = "at_only"
    service.s.images_enabled = True
    requests = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def download(client, ref, scope):
        requests.append(ref.file)
        if ref.file == "current":
            started.set()
            await release.wait()

    monkeypatch.setattr(service.images, "cached_one", download)
    source = _group_msg(message, "10").model_copy(
        update={"images": [ImageRef(file="quoted")], "addressed": False, "text": "原图"}
    )
    current = _group_msg(message, "11", reply_ids=["10"], user_id="20000").model_copy(
        update={"images": [ImageRef(file="current")], "addressed": True, "text": "对比图片"}
    )
    assert await service.accept(source) == "ignored"
    assert await service.accept(current) == "accepted"
    task = service.enrichments.pop(service.store.event_key(current))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert await service.accept_event(_notice(source, withdrawn, time.time())) == "recalled"
    finally:
        release.set()
    assert await task == []
    assert requests == (["current"] if withdrawn == "10" else ["current", "quoted"])


async def test_bot_text_reply_can_still_request_the_recent_file(
    service, store, message, monkeypatch
):
    service.s.group_policies["onebot:40000"] = "at_only"
    upload = _group_msg(message, "18", user_id="20000").model_copy(
        update={"files": [FileRef(file_id="recent", name="recent.csv")], "addressed": False}
    )
    assert await service.accept(upload) == "ignored"
    assert await store.runtime.attention.record_sent(upload, {"message_id": 19})
    epoch = (await service.sessions.snapshot(upload))["epoch"]
    assert await service.sessions.receive_outgoing(upload, "19", "怎么处理？", expected_epoch=epoch)
    current = upload.model_copy(
        update={"event_id": "20", "text": "把刚才的文件转成图表", "files": [], "reply_ids": ["19"]}
    )
    assert await service.accept(current) == "accepted"
    resolved = service.hot.lookup(current, "20")
    assert resolved.attention_reason == "reply"
    refs = await service._collect_owner_turn_attachment_refs(resolved, [resolved])
    assert [ref.identity for _, ref in refs] == ["recent"]
    read = AsyncMock(return_value=LoadedTextFile("recent.csv", "a", 1, 1, "utf-8", False))
    monkeypatch.setattr(service.files, "read_one", read)
    files, _, consumed = await service._load_turn_files(resolved, [resolved], [], set(), {"20"})
    assert files[0]["filename"] == "recent.csv" and consumed == ["18"]


@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize(
    "media",
    [
        "forward",
        "node",
        "video",
        "other_video",
        "later_upload",
        "inline_text",
        "bundle_text",
        "quoted_bundle",
        "legacy_bundle",
        "quoted_wire",
        "prior_text",
    ],
)
async def test_group_file_order_survives_ring_eviction(
    service, store, message, monkeypatch, media, cold
):
    service.s.group_policies["onebot:40000"] = "at_only"
    service.context_resolver.transport = AsyncMock()
    node = {"user_id": "30000", "content": [{"type": "text", "data": {"text": "本周的公开活动"}}]}
    inline = {"type": "node", "data": node}
    bundle = {"type": "forward", "data": {"id": "textonly"}}

    async def resolve(action, params):
        if action == "get_msg":
            return {
                "message_id": 9,
                "message_type": "group",
                "group_id": 40000,
                "sender": {"user_id": "30000"},
                "message": [inline],
            }
        return {"messages": [node] if params["id"] == "textonly" else []}

    service.context_resolver.transport.call.side_effect = resolve
    now = int(time.time())
    uploader = 30000 if media == "other_video" else 20000

    async def send(event, *segments, uid=uploader):
        return await service.accept_event(
            {
                "post_type": "message",
                "message_type": "group",
                "self_id": 10000,
                "user_id": uid,
                "group_id": 40000,
                "message_id": event,
                "time": now,
                "message": list(segments),
            }
        )

    def document(key):
        return {"type": "file", "data": {"file_id": key, "name": f"{key}.csv"}}

    # Select an older forwarded text, with an unrelated upload in between.
    if media == "quoted_bundle":
        assert await send(9, bundle) == "ignored"
    elif media == "legacy_bundle":
        await service.sessions.receive(
            _group_msg(message, "9", user_id="20000").model_copy(
                update={
                    "text": "[合并转发]\n[转发记录 - 群友(QQ:30000)]: 本周的公开活动",
                    "command_text": "",
                    "context_expanded": True,
                    "addressed": False,
                }
            )
        )
    assert await send(10, document("old")) == "ignored"
    current = []
    if media in {"inline_text", "bundle_text"}:
        current = [inline if media == "inline_text" else bundle]
    elif media in {"quoted_bundle", "quoted_wire", "legacy_bundle"}:
        current = [{"type": "reply", "data": {"id": "9"}}]
    elif media != "later_upload":
        segment = {
            "forward": {"type": "forward", "data": {"id": "unavailable"}},
            "node": {"type": "node", "data": {"content": []}},
            "prior_text": bundle,
        }.get(media, {"type": "video", "data": {"file": "video"}})
        assert await send(11, segment) == "ignored"
    assert (
        await send(
            12,
            {"type": "at", "data": {"qq": 10000}},
            *current,
            {"type": "text", "data": {"text": "请整理这条转发" if current else "请看刚才的文件"}},
            uid=20000,
        )
        == "accepted"
    )
    job = await store.claim()
    request = Message.model_validate(job["payload"])
    if current:
        assert request.contains_forward and not request.forwarded
        assert "本周的公开活动" in request.text and not request.context_status
    if cold:
        service.hot.clear(request)
    if media == "later_upload":
        await send(13, document("future"))
    refs = await service._collect_owner_turn_attachment_refs(request, [request])
    assert [ref.identity for _, ref in refs] == (
        ["old"] if media == "later_upload" and not cold else []
    )

    async def read(ref, *args, **kwargs):
        return LoadedTextFile(ref.name, "sample", 6, 6, "utf-8", False)

    reader = AsyncMock(side_effect=read)
    monkeypatch.setattr(service.files, "read_one", reader)
    await service.process(job)
    (payload,) = [data for kind, data, *_ in service.ai.calls if kind == "generate"]
    expected = ["old.csv"] if media == "later_upload" else []
    assert [f["filename"] for f in payload.get("file_attachments", [])] == expected
    assert reader.await_count == len(expected)


async def test_ordinary_followup_can_still_refer_to_a_recent_file(service, message, monkeypatch):
    upload = message.model_copy(
        update={"event_id": "10", "files": [FileRef(file_id="recent", name="recent.csv")]}
    )
    service.hot.observe(upload)
    current = message.model_copy(update={"event_id": "11", "text": "帮我看一下刚才的文件"})
    service.hot.observe(current)
    refs = await service._collect_owner_turn_attachment_refs(current, [current])
    assert [ref.identity for _, ref in refs] == ["recent"]
    read = AsyncMock(return_value=LoadedTextFile("recent.csv", "sample", 6, 6, "utf-8", False))
    monkeypatch.setattr(service.files, "read_one", read)
    files, _, consumed = await service._load_turn_files(current, [current], [], set(), {"11"})
    assert files[0]["filename"] == "recent.csv" and consumed == ["10"]


@pytest.mark.parametrize("withdrawn", ["11", "10", "8"])
async def test_surviving_batch_member_cannot_see_withdrawn_predecessor(
    service, store, message, monkeypatch, withdrawn
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    service.s.group_debounce_seconds = 2
    service.s.group_debounce_max_seconds = 5
    service.s.group_policies["onebot:40000"] = "at_only"
    group = _group_msg(message, "9").model_copy(update={"text": "保留的前文", "addressed": True})
    await store.runtime.filters.remember_group(group)
    quoted = withdrawn != "11"
    if withdrawn == "8":
        service.hot.observe(group.model_copy(update={"event_id": "8", "text": "撤回标记"}))
        middle = group.model_copy(update={"event_id": "10", "text": "中间引用", "reply_ids": ["8"]})
        service.hot.observe(await service.context_resolver.resolve(middle))
    elif quoted:
        service.hot.observe(group.model_copy(update={"event_id": "10", "text": "撤回标记"}))
    first = group.model_copy(
        update={
            "event_id": "11",
            "text": "讨论上条" if quoted else "撤回标记",
            "reply_ids": ["10"] if quoted else [],
        }
    )
    assert await service.accept(first) == "accepted"
    now += 0.1
    last = group.model_copy(update={"event_id": "12", "text": "现在的问题", "created_at": now})
    assert await service.accept(last) == "accepted"
    assert await service.accept_event(_notice(group, withdrawn, now)) == "recalled"
    # A restart may clear the in-memory ring before the batch is claimed.
    service.hot.clear(group)
    now += 5
    job = await store.claim()
    assert [m["event_id"] for m in job["batch_messages"]] == ["12"]
    await service.process(job)
    screens = [c for c in service.ai.calls if c[0] == "screen" and c[3]["purpose"] == "message"]
    assert len(screens) == 1 and screens[0][3]["relevance_context"] == ["保留的前文"]
    assert any(
        c[0] == "generate" and c[1]["current_message"] == "现在的问题" for c in service.ai.calls
    )
    assert "撤回标记" not in str(service.ai.calls)


async def test_late_nested_recall_clears_expansion_and_outbox_but_preserves_other_context(
    service, store, message, monkeypatch
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    group = _group_msg(message, "9").model_copy(update={"text": "撤回标记", "addressed": True})
    service.hot.observe(group)
    intermediate = group.model_copy(
        update={"event_id": "10", "text": "中间引用", "reply_ids": ["9"]}
    )
    service.hot.observe(await service.context_resolver.resolve(intermediate))
    quoted = group.model_copy(update={"event_id": "11", "text": "继续讨论", "reply_ids": ["10"]})
    assert await service.accept(quoted) == "accepted"
    now += 10
    job = await store.claim()
    original = Message.model_validate(job["payload"])
    assert original.reply_ids == ["10"] and original.context_reply_ids == ["9"]
    assert original.text.count("撤回标记") == 1
    await service.process(job)
    assert "撤回标记" in str((await service.sessions.snapshot(group))["recent_messages"])
    # Model turnover in the independently capped ingress journal.
    async with service.sessions.database(group) as (db, key):
        await db.execute("DELETE FROM received_messages")
        async with db.execute("SELECT quote_sources FROM recent_messages") as cur:
            raw = (await cur.fetchone())[0]
        assert store.vault.open(key + ":quotes:" + job["id"], raw) == ["10", "9"]
    await service.accept_event(_notice(group, "8", now))
    assert "撤回标记" in str((await service.sessions.snapshot(group))["recent_messages"])
    service.hot.clear(group)
    await service.accept_event(_notice(group, "9", now))
    assert (await store.one("SELECT status FROM outbox WHERE id=?", (job["id"],)))[0] == "cancelled"
    service.ai.calls.clear()
    later = group.model_copy(update={"event_id": "12", "text": "换个问题", "created_at": now})
    assert await service.accept(later) == "accepted"
    now += 10
    await service.process(await store.claim())
    recent = next(c[1]["recent_messages"] for c in service.ai.calls if c[0] == "generate")
    assert any(item["text"] == "继续讨论" for item in recent)
    assert "撤回标记" not in str(service.ai.calls)


@pytest.mark.parametrize("stage", ["gather", "outbox"])
async def test_recall_invalidates_another_turn_already_using_the_quote(
    service, store, message, monkeypatch, stage
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    group = _group_msg(message, "9").model_copy(update={"text": "撤回标记", "addressed": True})
    service.hot.observe(group)
    first = group.model_copy(update={"event_id": "11", "text": "看看这个", "reply_ids": ["9"]})
    assert await service.accept(first) == "accepted"
    now += 6
    await service.process(await store.claim())
    assert await service.deliver_once()
    service.ai.calls.clear()
    later = group.model_copy(update={"event_id": "12", "text": "继续说", "created_at": now})
    assert await service.accept(later) == "accepted"
    now += 6
    job = await store.claim()
    if stage == "gather":
        entered = asyncio.Event()
        gather = service._phase_gather_context

        async def hold(ctx):
            await gather(ctx)
            assert "撤回标记" in str(ctx.payload["recent_messages"])
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(service, "_phase_gather_context", hold)
        working = asyncio.create_task(service.process(job))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert await service.accept_event(_notice(group, "9", now)) == "recalled"
            await asyncio.wait_for(working, 3)
        finally:
            working.cancel()
            await asyncio.gather(working, return_exceptions=True)
        assert not any(c[0] == "generate" for c in service.ai.calls)
        assert (await store.one("SELECT status FROM jobs WHERE id=?", (job["id"],)))[
            0
        ] == "cancelled"
    else:
        await service.process(job)
        assert (await store.one("SELECT status FROM outbox WHERE id=?", (job["id"],)))[
            0
        ] == "pending"
        assert await service.accept_event(_notice(group, "9", now)) == "recalled"
        assert (await store.one("SELECT status FROM outbox WHERE id=?", (job["id"],)))[
            0
        ] == "cancelled"
    assert not await service.deliver_once()
    assert len(service.sender.sent) == 1


async def test_cached_long_chain_keeps_nearest_six_sources_without_duplicating_them(
    settings, message, service, monkeypatch
):
    cache = {}

    async def lookup(_, ref):
        return cache[ref]

    resolver = MessageContextResolver(settings, None, lookup)
    for n in range(1, 9):
        item = _group_msg(message, str(n), reply_ids=[str(n - 1)] if n > 1 else [])
        if n in {1, 7}:
            item = item.model_copy(
                update={
                    "images": [ImageRef(file=f"photo{n}")],
                    "files": [FileRef(file_id=f"file{n}")],
                    "audios": [AudioRef(file=f"audio{n}")],
                }
            )
        cache[str(n)] = await resolver.resolve(item.model_copy(update={"text": f"回复层{n}"}))
    latest = cache["8"]
    assert latest.reply_ids == ["7"]
    assert set(latest.quoted_event_ids) == set("234567")
    assert "回复层1" not in latest.text and "truncated" in latest.context_status
    assert all(latest.text.count(f"回复层{n}") == 1 for n in range(2, 9))
    assert [ref.identity for ref in latest.images + latest.files + latest.audios] == [
        "photo7",
        "file7",
        "audio7",
    ]
    command = latest.model_copy(update={"user_id": "20000", "command_text": "/存表情 大笑"})
    fetch = AsyncMock(return_value=b"sample")
    monkeypatch.setattr(service.images, "fetch_raw", fetch)
    monkeypatch.setattr(service.memes, "upload_bytes", AsyncMock(return_value={"label": "大笑"}))
    assert "已存好" in await service.command(command)
    assert fetch.await_args.args[0].identity == "photo7"


@pytest.mark.parametrize("during_delivery", [False, True])
async def test_nearby_context_recall_cancels_reply_without_granting_addressing(
    service, store, message, monkeypatch, during_delivery
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    service.s.group_policies["onebot:40000"] = "at_only"
    group = _group_msg(message, "9").model_copy(
        update={"text": "屏幕上写着春山", "addressed": False}
    )
    assert await service.accept(group) == "ignored"
    now += 1
    question = group.model_copy(
        update={"event_id": "12", "text": "上面写了什么", "addressed": True, "created_at": now}
    )
    assert await service.accept(question) == "accepted"
    job = await store.claim()
    await service.process(job)
    generated = next(c[1] for c in service.ai.calls if c[0] == "generate")
    assert "春山" in str(generated["nearby_group_context"])
    assert generated["allowed_reply_ids"] == ["12"]
    if during_delivery:
        reply = await store.claim_reply()
        assert not reply.get("participants") or len(reply["participants"]) == 1
    assert await service.accept_event(_notice(group, "9", now)) == "recalled"
    if during_delivery:
        await service._deliver_reply(reply)
    assert not await service.deliver_once()
    assert not service.sender.sent
    assert (await store.one("SELECT status FROM outbox WHERE id=?", (job["id"],)))[0] == "cancelled"


async def test_untracked_cached_quote_chain_is_not_replayed_after_upgrade(service, store, message):
    legacy = _group_msg(message, "11", reply_ids=["10"]).model_copy(
        update={
            "context_expanded": True,
            "text": "后文\n[引用 群友 的消息: 中间\n[引用 群友 的消息: 已撤回]]",
        }
    )
    await service.sessions.receive(legacy)
    await store.groups.observe(legacy)
    await store.runtime.filters.remember_group(legacy)
    await service.accept_event(_notice(legacy, "9", legacy.created_at))
    current = _group_msg(message, "12", reply_ids=["11"]).model_copy(
        update={"text": "接下来呢", "addressed": True}
    )
    assert await service.accept(current) == "accepted"
    await service.process(await store.claim())
    assert any(c[0] == "generate" for c in service.ai.calls)
    assert "已撤回" not in str(service.ai.calls)


@pytest.mark.sqlite_durable
async def test_upgrade_removes_old_recalled_quotes_before_the_first_turn(
    service, store, message, monkeypatch
):
    now = message.created_at
    monkeypatch.setattr(time, "time", lambda: now)
    group = _group_msg(message, "9")
    old = SessionManager(service.s, store)
    direct = "保留原文"
    stale = group.model_copy(
        update={
            "event_id": "11",
            "text": direct + '\n[引用 群友(QQ:30000) 的消息: "已撤回"]',
            "reply_ids": ["9"],
            "context_expanded": True,
        }
    )
    clean = stale.model_copy(
        update={
            "event_id": "12",
            "reply_ids": ["8"],
            "text": '另外一条\n[引用 群友(QQ:30000) 的消息: "未撤回"]',
        }
    )
    plain = stale.model_copy(
        update={"event_id": "13", "reply_ids": [], "text": "这是原文\n[引用 是一个标记示例]"}
    )
    # Old OneBot receipts held only top-level IDs. The source of a nested
    # expansion cannot be proven, even with an intact recent receipt.
    nested = clean.model_copy(
        update={
            "event_id": "14",
            "text": clean.text + '\n[引用 我自己(吉米奈喵) 的消息: "旧嵌套内容"]',
        }
    )
    missing = clean.model_copy(
        update={"event_id": "15", "text": clean.text.replace("另外一条", plain.text)}
    )
    for item in (stale, clean, plain, nested):
        await old.receive(item)
    await old.admit_history(group, [stale, clean, plain, nested, missing], expected_epoch=0)
    await _insert_recall(store, group)
    # Recreate the previous three-column schema with the original encrypted rows.
    with sqlite3.connect(old.path(group)) as db:
        db.execute("ALTER TABLE recent_messages DROP COLUMN quote_sources")
        before = dict(db.execute("SELECT id,payload FROM recent_messages"))
        db.execute(
            "INSERT INTO interaction_chains VALUES (?,?,?)",
            ("chat", store.vault.seal(old.key(group) + ":chain:chat", {}), now + 1000),
        )

    # A read-only probe or an aborted migration cannot consume the upgrade.
    async with service.sessions.database(group, readonly=True) as (db, _):
        async with db.execute("PRAGMA table_info(recent_messages)") as cur:
            assert "quote_sources" not in {r[1] for r in await cur.fetchall()}
    with pytest.raises(RuntimeError, match="abort migration"):
        async with service.sessions.database(group):
            raise RuntimeError("abort migration")
    with sqlite3.connect(old.path(group)) as db:
        assert "quote_sources" not in {
            r[1] for r in db.execute("PRAGMA table_info(recent_messages)")
        }
        assert dict(db.execute("SELECT id,payload FROM recent_messages")) == before

    later = group.model_copy(update={"event_id": "16", "text": "新问题", "addressed": True})
    assert await service.accept(later) == "accepted"
    now += 10
    await service.process(await store.claim())
    prompt = next(c[1] for c in service.ai.calls if c[0] == "generate")
    assert [m["text"] for m in prompt["recent_messages"]] == [
        direct,
        clean.text,
        plain.text,
        "另外一条",
        plain.text,
    ]
    assert not prompt["interaction_chains"] and prompt["history_revision"] == 1
    reopened = SessionManager(service.s, store)
    async with reopened.database(group) as (db, key):
        async with db.execute("SELECT id,payload,quote_sources FROM recent_messages") as cur:
            rows = {i: (blob, refs) for i, blob, refs in await cur.fetchall()}
        assert rows[2][0] == before[2] and rows[3] == (before[3], None)
        assert store.vault.open(key + ":quotes:" + store.event_key(clean), rows[2][1]) == ["8"]
    assert (await reopened.snapshot(group))["history_revision"] == 1
    assert await reopened.invalidate_chains(group, recalled_event_id="8") == {2}


async def test_new_literal_quote_marker_is_not_legacy_history(settings, store, message):
    msg = message.model_copy(update={"text": '文档示例\n[引用 群友(QQ:30000) 的消息: "示例内容"]'})
    sessions = SessionManager(settings, store)
    await sessions.admit_history(msg, [msg], expected_epoch=0)
    reopened = SessionManager(settings, store)
    assert not await reopened.invalidate_chains(msg, recalled_event_id="99")
    assert (await reopened.snapshot(msg))["recent_messages"][0]["text"] == msg.text


async def test_filter_preserves_clean_legacy_excerpts_and_checks_live_and_durable_recalls(
    service, store, message
):
    filters = store.runtime.filters
    group = _group_msg(message, "current")
    await filters.initialize()
    scope = filters._group_scope(group)
    for ref, text in (
        ("1", "旧前文"),
        ("2", "旧引用\n[引用 群友 的消息: 已撤回]"),
        ("3", "旧撤回"),
    ):
        event = store.event_key(group.model_copy(update={"event_id": ref}))
        async with store.transaction():
            await store.db.execute(
                "INSERT INTO gateway_group_context VALUES (?,?,?,?,?)",
                (
                    scope,
                    event,
                    time.time(),
                    group.created_at,
                    store.vault.seal("group-context:" + scope + event, text),
                ),
            )
    await _insert_recall(store, group, "3")
    live = group.model_copy(update={"event_id": "4", "text": "新引用", "reply_ids": ["5"]})
    await filters.remember_group(live)
    await filters.remember_group(group)
    assert await filters.group_context(group) == ["旧前文", "新引用"]
    service.hot.recall(live, "5")
    assert await filters.group_context(group) == ["旧前文"]


async def test_multi_member_batch_uses_single_lock_and_single_query(
    service, store, message, monkeypatch
):
    members = [
        _group_msg(message, "e1", reply_ids=["r1", "r2"]),
        _group_msg(message, "e2", reply_ids=["r3"]),
        _group_msg(message, "e3", reply_ids=["r4", "r5"]),
    ]
    lock, queries = _instrument_store(store, monkeypatch)

    assert await service.recalled(members) is False
    assert lock.acquisitions == 1
    assert len(queries) == 1
    sql, params = queries[0]
    assert "FROM message_recalls WHERE event IN (" in sql
    assert "LIMIT 1" in sql
    assert len(params) == 8


async def test_hot_cache_short_circuits_without_lock_or_sql(service, store, message, monkeypatch):
    m1 = _group_msg(message, "e1", reply_ids=["r1"])
    m2 = _group_msg(message, "e2", reply_ids=["r2", "r3"])
    # Mark a later member's nested reply_id in HotRing; earlier refs are NOT in HotRing.
    service.hot.recall(m2, "r3")
    lock, queries = _instrument_store(store, monkeypatch)

    assert await service.recalled([m1, m2]) is True
    assert lock.acquisitions == 0
    assert queries == []


async def test_hot_cache_short_circuits_even_when_earlier_member_recalled_in_db(
    service, store, message, monkeypatch
):
    m1 = _group_msg(message, "e1")
    m2 = _group_msg(message, "e2")
    await _insert_recall(store, m1)
    service.hot.recall(m2, "e2")
    lock, queries = _instrument_store(store, monkeypatch)

    assert await service.recalled([m1, m2]) is True
    assert lock.acquisitions == 0
    assert queries == []


async def test_empty_members_performs_no_lock_or_sql(service, store, monkeypatch):
    lock, queries = _instrument_store(store, monkeypatch)

    assert await service.recalled([]) is False
    assert await service.recalled(x for x in ()) is False
    assert lock.acquisitions == 0
    assert queries == []


async def test_recall_hits_on_event_id_and_nested_reply_ids_in_sqlite(
    service, store, message, monkeypatch
):
    m1 = _group_msg(message, "101", reply_ids=["90"])
    m2 = _group_msg(message, "102", reply_ids=["91", "92"])
    m3 = _group_msg(message, "103", reply_ids=["93"])

    # 1. Hit on a member's own event_id (persisted in SQLite, HotRing empty)
    await _insert_recall(store, m2)
    service.hot = HotRing()
    lock, queries = _instrument_store(store, monkeypatch)
    assert await service.recalled([m1, m2, m3]) is True
    assert lock.acquisitions == 1
    assert len(queries) == 1

    # Clear recalls table and verify nested reply_id hit across a different member
    async with store.transaction():
        await store.db.execute("DELETE FROM message_recalls")
    await _insert_recall(store, m3, ref="92")

    lock2, queries2 = _instrument_store(store, monkeypatch)
    # m1 & m3 don't reference "92", so batch [m1, m3] misses
    assert await service.recalled([m1, m3]) is False
    assert lock2.acquisitions == 1
    assert len(queries2) == 1

    # Including m2 (which has reply_id="92") hits in SQLite with 1 query
    assert await service.recalled([m1, m2, m3]) is True
    assert lock2.acquisitions == 2
    assert len(queries2) == 2


async def test_duplicate_refs_deduplicated_while_preserving_conversation_isolation(
    service, store, message, monkeypatch
):
    # Same conversation: overlapping event_ids and reply_ids collapse to 3 unique keys (e1, e2, e3)
    m1 = _group_msg(message, "e1", reply_ids=["e2", "e1"])
    m2 = _group_msg(message, "e2", reply_ids=["e1", "e3"])
    m3 = _group_msg(message, "e1", reply_ids=["e3", "e2"])
    # Different conversation with same event_id "e1": must keep a distinct event_key
    m_other = _group_msg(message, "e1", conversation_id="50000")

    lock, queries = _instrument_store(store, monkeypatch)
    assert await service.recalled([m1, m2, m3, m_other]) is False
    assert lock.acquisitions == 1
    assert len(queries) == 1
    _, params = queries[0]
    expected_keys = [
        store.event_key(m1.model_copy(update={"event_id": "e1"})),
        store.event_key(m1.model_copy(update={"event_id": "e2"})),
        store.event_key(m1.model_copy(update={"event_id": "e3"})),
        store.event_key(m_other.model_copy(update={"event_id": "e1"})),
    ]
    assert list(params) == expected_keys

    # Recalling "e1" in group 50000 must NOT flag group 40000, and MUST flag group 50000
    await _insert_recall(store, m_other)
    assert await service.recalled([m1, m2, m3]) is False
    assert await service.recalled([m1, m_other]) is True


async def test_large_batch_chunks_under_single_lock_and_short_circuits_on_hit(
    service, store, message, monkeypatch
):
    # 1050 unique refs -> chunks of 500, 500, 50
    members = [_group_msg(message, f"ev-{i}") for i in range(1050)]

    # 1. Miss across all chunks: 1 lock, 3 chunked queries (500, 500, 50)
    lock, queries = _instrument_store(store, monkeypatch)
    assert await service.recalled(members) is False
    assert lock.acquisitions == 1
    assert [len(params) for _, params in queries] == [500, 500, 50]

    # 2. Hit in the final chunk (index 1049): 1 lock, 3 queries, returns True
    await _insert_recall(store, members[1049])
    lock2, queries2 = _instrument_store(store, monkeypatch)
    assert await service.recalled(members) is True
    assert lock2.acquisitions == 1
    assert [len(params) for _, params in queries2] == [500, 500, 50]

    # 3. Hit in the second chunk (index 600): 1 lock, stops after 2 queries
    await _insert_recall(store, members[600])
    lock3, queries3 = _instrument_store(store, monkeypatch)
    assert await service.recalled(members) is True
    assert lock3.acquisitions == 1
    assert [len(params) for _, params in queries3] == [500, 500]

    # 4. Hit in the first chunk (index 5): 1 lock, stops after 1 query
    await _insert_recall(store, members[5])
    lock4, queries4 = _instrument_store(store, monkeypatch)
    assert await service.recalled(members) is True
    assert lock4.acquisitions == 1
    assert [len(params) for _, params in queries4] == [500]
