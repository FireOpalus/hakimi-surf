"""Telegram may confirm a polled update only after the kernel decides admission."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hakimi.app import create_app
from hakimi.audio_media import is_direct_audio
from hakimi.life_engine import LifeEngine
from hakimi.models import Message
from hakimi.security import Rejected, authorize
from hakimi.social import OwnerBinding, bound_owner
from hakimi.social_chat_config import cached_remote_chat_config, load_remote_chat_config
from hakimi_plugin_sdk import HakimiPluginClient, PluginRpcError
from plugins.telegram import TelegramPlugin
from plugins.telegram.media_access import MediaGrants
from tests.fakes import FakeGateway
from tests.test_admin import admin_api as admin_api
from tests.test_plugin_sdk import _FakeSocket, _make_config
from tests.test_plugin_telegram import (
    BOT_ID,
    BOT_TOKEN,
    FRIEND_UID,
    GROUP_ID,
    OWNER_UID,
    _chat_actions_json,
    _FakeTelegramApi,
    _LoopbackBridge,
    _make_png_bytes,
    _start_connected_plugin,
    _stop_connected_plugin,
    _wait_until,
)


def _update(uid: int, user: str = OWNER_UID) -> dict[str, Any]:
    return {
        "update_id": uid,
        "message": {
            "message_id": uid + 100,
            "date": int(time.time()),
            "chat": {"id": int(user), "type": "private"},
            "from": {"id": int(user), "is_bot": False},
            "text": "收到消息了吗",
        },
    }


def _document_update(user: str = OWNER_UID) -> dict[str, Any]:
    update = _update(10, user)
    msg = update["message"]
    msg["caption"] = msg.pop("text")
    msg["document"] = {
        "file_id": "TG_notes_1",
        "file_name": "notes.txt",
        "file_size": 12,
        "mime_type": "text/plain",
    }
    return update


@pytest.fixture
async def connected_telegram(settings: Any) -> AsyncIterator[tuple[Any, Any, Any]]:
    settings = settings.model_copy(
        update={
            "onebot_enabled": False,
            "qq_enabled": False,
            "queue_capacity": 1,
            "owner_delivery_platform": "telegram",
            "social_owner_bindings": {"telegram": OwnerBinding(bot_id=BOT_ID, user_id=OWNER_UID)},
        }
    )
    app = create_app(settings, gateway_factory=lambda *_: FakeGateway(), start_workers=False)
    async with app.router.lifespan_context(app):
        svc = app.state.service
        plugin, bridge, runner = await _start_connected_plugin(
            svc, svc.plugin_bus, _FakeTelegramApi()
        )
        try:
            yield plugin, bridge, svc
        finally:
            await _stop_connected_plugin(plugin, bridge, runner)


_CONFIG_URL = "/admin/api/social-chat/telegram/config"
_SWITCH_URL = "/admin/api/life/modules/telegram/enabled"
_CREDENTIAL_URL = "/admin/api/plugins/telegram"
_ALLOW_FRIEND = {"private_mode": "owner_and_allowlist", "allowed_users": [FRIEND_UID]}


@pytest.mark.parametrize("revoke", ["before", "during", "reenable", "never"])
async def test_hands_result_rechecks_group_push_after_generation(
    connected_telegram, monkeypatch, revoke
):
    from hakimi.hands_bridge import _deliver_hands_direct_reply

    plugin, _, svc = connected_telegram
    tg = svc.modules.get("telegram")

    async def disable():
        assert await tg.push_config({"allowed_groups": [GROUP_ID], "proactive_groups": []})
        assert not plugin.proactive_groups and not tg.proactive_groups()

    generate = svc.ai.generate

    async def interrupted(*args, **kwargs):
        response = await generate(*args, **kwargs)
        if revoke == "during":
            await disable()
        elif revoke == "reenable":
            await svc.life_engine.set_module_enabled(tg, False)
            await _wait_until(lambda: not plugin.client.module_enabled)
            await svc.life_engine.set_module_enabled(tg, True)
            await _wait_until(plugin._can_poll)
        return response

    monkeypatch.setattr(svc.ai, "generate", interrupted)
    if revoke == "before":
        await disable()
    await _deliver_hands_direct_reply(
        svc,
        event_type="hands_topic_updated",
        reply_scope=f"telegram:{GROUP_ID}",
        business_key="",
        evidence_payload={"topic_key": "demo", "report": "简报"},
        intent_note="跟踪",
        clock_fn=time.time,
    )
    assert any(c[0] == "generate" for c in svc.ai.calls) == (revoke != "before")
    assert len(plugin.api.sent_messages) == int(revoke == "never")


@pytest.mark.parametrize("case", ["direct", "forward", "legacy", "automatic", "reply"])
async def test_telegram_media_origin_survives_ingress_and_queue(connected_telegram, case):
    plugin, _, svc = connected_telegram
    original = _document_update()
    doc = original["message"]
    if case in {"forward", "reply"}:
        doc["forward_origin"] = {
            "type": "user",
            "date": doc["date"] - 1,
            "sender_user": {"id": int(FRIEND_UID)},
        }
    elif case == "legacy":
        doc["forward_sender_name"] = "hidden original author"
    elif case == "automatic":
        doc["is_automatic_forward"] = True
    if case == "reply":
        update = _update(11)
        msg = update["message"]
        msg["caption"] = msg.pop("text")
        msg["photo"] = [{"file_id": "own_photo", "width": 200, "height": 200}]
        msg["reply_to_message"] = doc
    else:
        update = original
    assert await plugin._process_poll_batch([update]) == (update["update_id"] + 1, False)
    received = Message.model_validate((await svc.store.claim())["payload"])
    assert received.forwarded == (case not in {"direct", "reply"})
    (file,) = received.files
    assert file.identity == "plugin_media:telegram:TG_notes_1"
    if case == "direct":
        assert file.sender_id == OWNER_UID and file.origin == "telegram_document"
    else:
        assert not file.sender_id and not file.sender_nickname and file.origin == "转发消息"
    allowed = await svc._collect_owner_turn_attachment_refs(received, [received])
    assert [kind for kind, _ in allowed] == {"direct": ["file"], "reply": ["image"]}.get(case, [])


@pytest.mark.parametrize(
    "group, caption, expected",
    [
        (False, "帮我查一下这张图", None),
        (False, "请帮我查一下这张图", None),
        (True, "能帮我查一下这张图吗", None),
        (True, "帮我查一下这张图是真的吗", None),
        (False, "查一下图片的出处", None),
        (False, "帮我查一下图里的东西", None),
        (True, "帮我查一下", None),
        (True, "帮我查一下这张图", None),
        (True, "帮我查一下刚才那张图的出处", None),
        (True, "帮我查一下上面那张图", None),
        (True, "帮我查一下图片里的英伟达股价", "帮我查一下图片里的英伟达股价"),
        (False, "/搜索 这张图", "这张图"),
    ],
)
async def test_telegram_photo_search_uses_the_model_for_bare_references(
    connected_telegram, group, caption, expected
):
    from hakimi.routing import RouteDecision
    from hakimi.web_search import WebSearchConfig

    plugin, _, svc = connected_telegram
    await svc.store.runtime.web_search.save(WebSearchConfig(enabled=True))
    svc.ai.intent = RouteDecision("chat", tier=1, need_external_lookup=True)
    plugin.api.files["photo"] = (_make_png_bytes(), "photo.png")
    update = _update(11)
    msg = update["message"]
    msg.pop("text")
    msg["photo"] = [{"file_id": "photo", "width": 200, "height": 200}]
    if group:
        mention = "@" + plugin.bot_username.upper()
        msg["chat"] = {"id": int(GROUP_ID), "type": "supergroup"}
        msg["caption_entities"] = [{"type": "mention", "offset": 0, "length": len(mention)}]
        caption = f"{mention} {caption}"
    msg["caption"] = caption
    if group and caption.endswith(("帮我查一下这张图", "刚才那张图的出处", "上面那张图")):
        # An unaddressed photo stays in recent group context, outside the claimed batch.
        svc.s.group_policies[f"telegram:{GROUP_ID}"] = "at_only"
        photo = _update(10)
        photo["message"].pop("text")
        photo["message"].update(chat=msg["chat"], photo=msg.pop("photo"))
        assert await plugin._process_poll_batch([photo]) == (11, False)
        assert not await svc.store.claim()
        msg.update(text=msg.pop("caption"), entities=msg.pop("caption_entities"))
    queries, generations = [], []

    async def search(query, *args, **kwargs):
        queries.append(query)
        return "模拟搜索结果"

    async def generate(payload, *args, **kwargs):
        generations.append((dict(payload), len(kwargs.get("images") or [])))
        if payload.get("web_search_requested"):
            return _chat_actions_json(bubbles=[""], search_query="英伟达最新股价")
        return _chat_actions_json()

    svc.ai.search = search
    svc.ai.generate = generate
    assert await plugin._process_poll_batch([update]) == (12, False)
    await svc.process(await svc.store.claim())
    assert svc.counters["job_done"] == 1
    assert queries == [expected or "英伟达最新股价"]
    assert len(generations) == (1 if expected else 2)
    first, images = generations[0]
    assert images == 1
    assert bool(first.get("web_search_requested")) == (expected is None)
    assert generations[-1][0]["web_search_status"] == "grounded"


async def test_recent_forward_stops_hands_from_substituting_older_uploads(connected_telegram):
    plugin, _, svc = connected_telegram
    for uid, file_id in enumerate(("old", "forward", "new"), 10):
        update = _document_update()
        update["update_id"] = uid
        msg = update["message"]
        msg["message_id"] = uid + 100
        msg["document"]["file_id"] = file_id
        if file_id == "forward":
            msg["forward_origin"] = {"type": "hidden_user"}
        assert await plugin._process_poll_batch([update]) == (uid + 1, False)
        job = await svc.store.claim()
        current = Message.model_validate(job["payload"])
        await svc.store.finish(job["id"])
        request = current.model_copy(
            update={
                "files": [],
                "event_id": str(uid + 200),
                "text": "请把刚刚的文件交给助手分析",
                "forwarded": False,
            }
        )
        svc.hot.observe(request)
        refs = await svc._collect_owner_turn_attachment_refs(request, [request])
        expected = [] if file_id == "forward" else [f"plugin_media:telegram:{file_id}"]
        assert [ref.identity for _, ref in refs] == expected


@pytest.mark.parametrize("media", ["photo", "sticker", "audio", "reply_sticker", "video"])
async def test_refused_media_cannot_substitute_an_older_file(connected_telegram, media):
    plugin, _, svc = connected_telegram
    plugin.api.files = {"TG_notes_1": (b"offline text", "notes.txt")}
    original = _document_update()
    forwarded, request = _update(11), _update(12)
    msg = forwarded["message"]
    msg.pop("text")
    msg["forward_origin"] = {"type": "hidden_user"}
    if media == "photo":
        msg["photo"] = [{"file_id": "photo", "width": 900, "height": 450}]
    elif media == "audio":
        msg["audio"] = {"file_id": "audio", "file_name": "demo.mp3"}
    elif media == "video":
        msg["video"] = {"file_id": "video", "width": 640, "height": 360, "duration": 2}
    else:
        msg["sticker"] = {"file_id": "sticker", "is_animated": False, "is_video": False}
    if media == "reply_sticker":
        request["message"]["reply_to_message"] = msg
    request["message"]["text"] = "请把刚转发的文件交给助手整理"
    updates = [original, request] if media == "reply_sticker" else [original, forwarded, request]
    for update in updates:
        assert await plugin._process_poll_batch([update]) == (update["update_id"] + 1, False)
        job = await svc.store.claim()
        if update is forwarded and media == "video":
            assert job is None  # Unsupported video is a boundary, not a new model turn.
            continue
        current = Message.model_validate(job["payload"])
        await svc.store.finish(job["id"])
    assert not await svc._collect_owner_turn_attachment_refs(current, [current])
    files, _, consumed = await svc._load_turn_files(
        current, [current], [], set(), {current.event_id}
    )
    assert not files and not consumed


@pytest.mark.parametrize("cold", [False, True])
async def test_captionless_group_video_cannot_promote_quote_or_reuse_old_upload(
    connected_telegram, cold
):
    plugin, _, svc = connected_telegram
    svc.s.group_policies[f"telegram:{GROUP_ID}"] = "at_only"
    plugin.api.files = {"TG_notes_1": (b"offline text", "notes.txt")}
    upload, video, request = _document_update(), _update(11), _update(12)
    upload["message"].pop("caption")
    chat = {"id": int(GROUP_ID), "type": "supergroup"}
    msg = video["message"]
    msg.pop("text")
    msg["video"] = {"file_id": "video", "width": 640, "height": 360, "duration": 2}
    msg["reply_to_message"] = {
        "message_id": 101,
        "chat": chat,
        "from": {"id": int(plugin.bot_id), "is_bot": True},
        "text": "请启动任务",
    }
    request["message"].update(
        text=f"@{plugin.bot_username} 请核对刚刚转发的文件",
        entities=[{"type": "mention", "offset": 0, "length": len(plugin.bot_username) + 1}],
    )
    for up in (upload, video, request):
        up["message"]["chat"] = chat
        assert await plugin._process_poll_batch([up]) == (up["update_id"] + 1, False)
        if up is not request:
            assert await svc.store.claim() is None
    job = await svc.store.claim()
    current = Message.model_validate(job["payload"])
    if cold:
        svc.hot.clear(current)
    assert not await svc._collect_owner_turn_attachment_refs(current, [current])
    await svc.process(job)
    (payload,) = [data for kind, data, *_ in svc.ai.calls if kind == "generate"]
    assert not payload.get("file_attachments")


@pytest.mark.parametrize(
    "ref", ["external", "other_chat", "video", "video_caption", "forward_text", "bot"]
)
async def test_unavailable_telegram_reply_never_selects_previous_document(connected_telegram, ref):
    plugin, _, svc = connected_telegram
    plugin.api.files = {"TG_notes_1": (b"offline text", "notes.txt")}
    assert await plugin._process_poll_batch([_document_update()]) == (11, False)
    await svc.store.finish((await svc.store.claim())["id"])
    update = _update(11)
    msg = update["message"]
    msg["text"] = "请把引用的文件交给助手核对"
    target = {"message_id": 101, "chat": msg["chat"], "from": msg["from"]}
    if ref == "external":
        msg["external_reply"] = {"origin": {"type": "hidden_user"}, "document": {"file_id": "x"}}
    else:
        if ref == "other_chat":
            target.update(chat={"id": int(FRIEND_UID)}, document={"file_id": "x"})
        elif ref == "bot":
            target["from"] = {"id": int(plugin.bot_id), "is_bot": True}
            target["text"] = "想让我查什么？"
        elif ref == "forward_text":
            target.update(forward_origin={"type": "hidden_user"}, text="转发文字")
        else:
            target.update(forward_origin={"type": "hidden_user"}, video={"file_id": "x"})
            if ref == "video_caption":
                target["caption"] = "请检查附件"
        msg["reply_to_message"] = target
    assert await plugin._process_poll_batch([update]) == (12, False)
    current = Message.model_validate((await svc.store.claim())["payload"])
    if ref in {"video", "video_caption", "forward_text", "bot"}:
        # An unavailable quoted item may block fallback to old files without
        # losing the user's direct words for search and command handling.
        assert current.command_text == msg["text"]
    refs = await svc._collect_owner_turn_attachment_refs(current, [current])
    files, _, consumed = await svc._load_turn_files(
        current, [current], [], set(), {current.event_id}
    )
    if ref == "bot":
        assert not current.context_status and len(refs) == 1
        assert [file["filename"] for file in files] == ["notes.txt"] and consumed == ["110"]
    else:
        if ref == "forward_text":
            assert current.contains_forward and not current.forwarded and not current.context_status
        else:
            assert current.context_status == ["reply_unavailable"]
        assert not refs and not files and not consumed


@pytest.mark.parametrize("seconds_later", [0, 5])
async def test_hands_does_not_attach_upload_admitted_after_command(
    connected_telegram, seconds_later
):
    plugin, _, svc = connected_telegram
    command, later = _update(9), _document_update()
    command["message"]["date"] = later["message"]["date"] - seconds_later
    command["message"]["text"] = "请助手调研当前环境天气"
    assert await plugin._process_poll_batch([command]) == (10, False)
    job = await svc.store.claim()
    earlier = Message.model_validate(job["payload"])
    await svc.store.finish(job["id"])
    assert await plugin._process_poll_batch([later]) == (11, False)
    assert not await svc._collect_owner_turn_attachment_refs(earlier, [earlier])
    assert not svc.hot.recent_with_files(earlier)


async def test_forwarded_entities_and_captions_do_not_grant_commands(connected_telegram):
    plugin, _, svc = connected_telegram
    update = _update(10)
    msg = update["message"]
    msg.update(text="/new-session", forward_origin={"type": "hidden_user"})
    assert await plugin._process_poll_batch([update]) == (11, False)
    received = Message.model_validate((await svc.store.claim())["payload"])
    assert received.forwarded and received.command_text == "" and "/new-session" in received.text
    assert await svc.command(received) is None

    msg["chat"] = {"id": int(GROUP_ID), "type": "supergroup"}
    msg["text"] = f"@{plugin.bot_username} hello"
    msg["entities"] = [{"type": "mention", "offset": 0, "length": len(plugin.bot_username) + 1}]
    parsed = plugin.parse_update(update)
    assert not parsed["addressed"] and not parsed["attention_reason"]
    msg.pop("forward_origin")
    assert plugin.parse_update(update)["addressed"]
    msg.pop("text")
    msg.update(caption="/学歌", forward_date=msg["date"] - 1)
    msg["audio"] = {"file_id": "audio_sample", "file_name": "demo.mp3"}
    audio = Message.model_validate(plugin.parse_update(update))
    assert not audio.files and not is_direct_audio(audio.audios[0])
    assert audio.command_text == ""


@asynccontextmanager
async def _telegram_plugin(svc, *, token=None):
    if token is None:
        token, _ = await svc.plugin_bus.create_plugin(
            "telegram", "TG", ["chat", "media", "sensors"]
        )
    plugin = TelegramPlugin(
        ws_url="ws://127.0.0.1:12141/ws/plugin",
        token=token,
        bot_token=BOT_TOKEN,
        owner_user_id=OWNER_UID,
        api=_FakeTelegramApi(),
        enable_polling=False,
    )
    try:
        yield plugin
    finally:
        await plugin.close()


@pytest.fixture
async def telegram_admin(admin_api):
    app, admin, _ = admin_api
    svc = app.state.service
    async with _telegram_plugin(svc) as plugin:
        yield plugin, svc, admin


def _owner_app(settings, *, owner=OWNER_UID):
    settings = settings.model_copy(
        update={
            "onebot_enabled": False,
            "qq_enabled": False,
            "owner_delivery_platform": "telegram",
            "proactive_dm_enabled": True,
            "social_owner_bindings": {"telegram": OwnerBinding(bot_id=BOT_ID, user_id=owner)},
        }
    )
    return create_app(settings, gateway_factory=lambda *_: FakeGateway(), start_workers=False)


@pytest.fixture
async def telegram_owner(settings):
    app = _owner_app(settings)
    async with app.router.lifespan_context(app):
        svc = app.state.service
        async with _telegram_plugin(svc) as plugin:
            yield plugin, svc


@asynccontextmanager
async def _connection(plugin, svc, *, pause_at=None):
    """Open a new WS without restarting Telegram or discarding its outstanding poll."""
    bridge = _LoopbackBridge(svc.plugin_bus, "telegram")
    paused, resume = asyncio.Event(), asyncio.Event()
    send = bridge._server_send

    async def pause_frame(raw):
        frame = json.loads(raw)
        if (frame.get("method") or frame["type"]) == pause_at:
            paused.set()
            await resume.wait()
        await send(raw)

    bridge._server_send = pause_frame
    plugin.client._connect_factory = bridge.connect_factory
    await plugin.client.start()
    try:
        if pause_at:
            await asyncio.wait_for(paused.wait(), 2)
        else:
            assert await plugin.client.wait_connected(timeout=2)
        yield resume
    finally:
        resume.set()
        await plugin.client.stop()
        await bridge.shutdown()


@pytest.mark.parametrize("pause_at", ["plugin.ready", "config.update"])
async def test_chat_revoke_while_connecting_wins_over_old_config(telegram_admin, pause_at):
    plugin, svc, admin = telegram_admin
    assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).status_code == 200
    async with _connection(plugin, svc, pause_at=pause_at) as resume:
        assert not plugin.client.connected
        assert svc.plugin_bus.get_chat_proxy("telegram") is None
        changed = await admin.put(_CONFIG_URL, json={"private_mode": "owner_only"})
        assert changed.status_code == 200 and not changed.json()["pushed"]
        resume.set()
        assert await plugin.client.wait_connected(timeout=2)
        proxy = svc.plugin_bus.get_chat_proxy("telegram")
        assert proxy._effective_remote_config("telegram").private_mode == "owner_only"
        assert plugin.private_mode == "owner_only" and not plugin.allowed_users
        assert await plugin._process_poll_batch([_update(10, FRIEND_UID)]) == (11, False)
        assert not await svc.store.one("SELECT 1 FROM jobs")


async def test_admin_changes_during_chat_ready_reach_the_live_proxy(telegram_admin):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc, pause_at="chat.ready") as resume:
        assert not plugin.client.connected and not svc.plugin_bus.is_plugin_online("telegram")
        saved = asyncio.create_task(admin.put(_CONFIG_URL, json=_ALLOW_FRIEND))
        try:
            await _wait_until(lambda: cached_remote_chat_config(svc.s, "telegram") is not None)
            assert not saved.done()
            assert (await admin.put(_SWITCH_URL, json={"enabled": False})).status_code == 200
        finally:
            resume.set()
        assert (await asyncio.wait_for(saved, 2)).json()["pushed"]
        assert plugin._private_allowed(FRIEND_UID)
        await _wait_until(lambda: not plugin._module_enabled)
        assert not plugin._can_poll()
        assert (await admin.put(_SWITCH_URL, json={"enabled": True})).status_code == 200
        await _wait_until(plugin._can_poll)
        assert await plugin._process_poll_batch([_update(10, FRIEND_UID)]) == (11, False)
        assert (await svc.store.claim())["payload"]["user_id"] == FRIEND_UID


@pytest.mark.parametrize("reset", [False, True])
async def test_cancelled_admin_request_keeps_committed_revocation_during_chat_ready(
    telegram_admin, reset
):
    plugin, svc, admin = telegram_admin

    def revoked():
        cfg = cached_remote_chat_config(svc.s, "telegram")
        return cfg is None if reset else cfg is not None and cfg.private_mode == "owner_only"

    assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).status_code == 200
    async with _connection(plugin, svc, pause_at="chat.ready") as resume:
        assert plugin._private_allowed(FRIEND_UID)
        request = asyncio.create_task(
            admin.delete(_CONFIG_URL)
            if reset
            else admin.put(_CONFIG_URL, json={"private_mode": "owner_only"})
        )
        try:
            await _wait_until(revoked)
            assert not request.done()
        finally:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
            resume.set()
        assert await plugin.client.wait_connected(timeout=2)
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        assert await plugin._process_poll_batch([_update(10, FRIEND_UID)]) == (11, False)
        assert not await svc.store.one("SELECT 1 FROM jobs")
    async with _connection(plugin, svc):
        assert not plugin._private_allowed(FRIEND_UID)


async def _cancel_on_commit(store, operation):
    loop = asyncio.get_running_loop()

    def trace(statement):
        if statement == "COMMIT":
            loop.call_soon_threadsafe(request.cancel)

    await store.db.set_trace_callback(trace)
    try:
        request = asyncio.create_task(operation)
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        await store.db.set_trace_callback(None)


@pytest.mark.parametrize("action", ["disable", "drop_chat", "rotate", "delete"])
async def test_cancelled_credential_change_closes_old_connection(telegram_admin, admin_api, action):
    plugin, svc, admin = telegram_admin
    app, _, _ = admin_api
    async with _connection(plugin, svc):
        await _wait_until(lambda: svc.modules.get("telegram").status_dict().get("bot_id") == BOT_ID)
        if action == "delete":
            request = admin.delete(_CREDENTIAL_URL)
        elif action == "rotate":
            request = admin.post(_CREDENTIAL_URL + "/rotate")
        else:
            body = {"enabled": False} if action == "disable" else {"scopes": ["sensors"]}
            request = admin.put(_CREDENTIAL_URL, json=body)
        await _cancel_on_commit(svc.store, request)
        async with app.state.admin_domain_locks["plugins"]:
            assert not svc.plugin_bus.is_plugin_online("telegram")
            assert svc.modules.get("telegram") is None
            cred = await svc.plugin_bus._load_cred("telegram")
            if action == "drop_chat":
                assert cred["allowed_scopes"] == ["sensors"]
            else:
                assert (
                    await svc.plugin_bus.authenticate("telegram", plugin.client.config.token)
                    is None
                )
                if action == "delete":
                    assert cred is None
                else:
                    assert cred["enabled"] is (action == "rotate")
        await _wait_until(lambda: not plugin.client.connected)
        assert await plugin._process_poll_batch([_update(10)]) == (None, True)
        assert not await svc.store.one("SELECT 1 FROM jobs")


async def test_cancelled_credential_disable_clears_offline_work_before_reconnect(telegram_admin):
    plugin, svc, admin = telegram_admin
    store = svc.store
    async with _connection(plugin, svc):
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        assert await plugin._process_poll_batch([_update(10)]) == (11, False)
        job = await store.claim()
        await store.enqueue_reply(job["id"], Message.model_validate(job["payload"]), "old")
        await store.finish(job["id"])
        assert await plugin._process_poll_batch([_update(11)]) == (12, False)
    assert svc.plugin_bus.paused_chat_platforms() == {"telegram"}
    await _cancel_on_commit(store, admin.put(_CREDENTIAL_URL, json={"enabled": False}))
    # The next admin write must wait for cancellation of both pending rows.
    assert (await admin.put(_CREDENTIAL_URL, json={"enabled": True})).status_code == 200
    assert not svc.plugin_bus.paused_chat_platforms()
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert not await svc.deliver_once()
        assert not await store.claim()
        assert not plugin.api.sent_messages
        for table in ("jobs", "outbox"):
            row = await store.one(f"SELECT payload FROM {table} WHERE status='cancelled'")
            assert row and row["payload"] is None
        assert await plugin._process_poll_batch([_update(12)]) == (13, False)
        assert (await store.claim())["payload"]["user_id"] == OWNER_UID


async def test_cancel_before_save_lock_does_not_apply_waiting_reset(telegram_admin, admin_api):
    _, svc, admin = telegram_admin
    app, _, _ = admin_api
    assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).status_code == 200
    waiting = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    lock = app.state.admin_domain_locks["groups"] = ObservedLock()
    async with lock:
        reset = asyncio.create_task(admin.delete(_CONFIG_URL))
        await asyncio.wait_for(waiting.wait(), 2)
        reset.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reset
    async with lock:
        config = await load_remote_chat_config(svc.store, "telegram")
        assert config is not None and FRIEND_UID in config.allowed_users


@pytest.mark.parametrize("reset", [True, False])
@pytest.mark.parametrize("pause_at", [None, "chat.ready"])
async def test_cancel_during_sqlite_commit_keeps_revocation(telegram_admin, reset, pause_at):
    plugin, svc, admin = telegram_admin
    assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).status_code == 200
    async with _connection(plugin, svc, pause_at=pause_at) as resume:
        assert plugin._private_allowed(FRIEND_UID)
        await _cancel_on_commit(
            svc.store,
            admin.delete(_CONFIG_URL)
            if reset
            else admin.put(_CONFIG_URL, json={"private_mode": "owner_only"}),
        )
        resume.set()
        assert await plugin.client.wait_connected(timeout=2)
        await _wait_until(lambda: not plugin._private_allowed(FRIEND_UID))
        cfg = await load_remote_chat_config(svc.store, "telegram")
        assert cfg == cached_remote_chat_config(svc.s, "telegram")
        assert (cfg is None) if reset else (cfg.private_mode == "owner_only")
        assert await plugin._process_poll_batch([_update(10, FRIEND_UID)]) == (11, False)
        assert not await svc.store.one("SELECT 1 FROM jobs")


@pytest.mark.parametrize("reset", [False, True])
async def test_config_refresh_keeps_unconfirmed_push_until_retry(telegram_admin, reset):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        if reset:
            assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        session = svc.plugin_bus.get_chat_proxy("telegram")._session

        async def change():
            if reset:
                return await admin.delete(_CONFIG_URL)
            return await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)

        svc.plugin_bus.rpc_timeout = 0.1
        async with session.send_lock:
            written = (await change()).json()
        assert written["online"] and not written["pushed"]
        assert plugin._private_allowed(FRIEND_UID) is reset
        refreshed = (await admin.get(_CONFIG_URL)).json()
        assert refreshed["config"] == written["config"]
        assert refreshed["source"] == ("env" if reset else "admin")
        assert refreshed["online"] and refreshed["pushed"] is False
        svc.plugin_bus.rpc_timeout = 2
        assert (await change()).json()["pushed"]
        assert plugin._private_allowed(FRIEND_UID) is not reset
        assert (await admin.get(_CONFIG_URL)).json()["pushed"] is True


async def test_reset_excludes_old_frame_after_domain_wait_timeout(telegram_admin):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        update = _update(10, FRIEND_UID)
        msg = Message.model_validate(plugin.parse_update(update))
        scope = svc.store.session_scope(msg)
        svc.plugin_bus.rpc_timeout = 0.25
        async with svc.ingress_scheduler.hold(scope):
            batch = asyncio.create_task(plugin._process_poll_batch([update]))
            await _wait_until(lambda: svc.ingress_scheduler.entries[scope][1] == 2)
            # A retry after a missing ACK may already be in the domain queue
            # ahead of the reset marker without having entered prepare_inbound.
            session = svc.modules.get("telegram")._session
            before = session.domain_enqueued_seq
            retry = asyncio.create_task(plugin._process_poll_batch([update]))
            await _wait_until(lambda: session.domain_enqueued_seq > before)
            assert (await admin.delete(_CONFIG_URL)).json()["pushed"]
            assert not plugin._private_allowed(FRIEND_UID) and not batch.done()
        assert await batch == (11, False)
        assert await retry == (11, False)
        assert not await svc.store.one("SELECT 1 FROM jobs")
        assert cached_remote_chat_config(svc.s, "telegram") is None
        # A later, explicit grant still takes effect on the same connection.
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        assert await plugin._process_poll_batch([_update(11, FRIEND_UID)]) == (12, False)
        assert (await svc.store.claim())["payload"]["user_id"] == FRIEND_UID


@pytest.mark.parametrize("reconnect", [True, False])
async def test_reset_blocks_admin_granted_jobs_before_model_calls(
    telegram_admin, admin_api, reconnect
):
    plugin, svc, admin = telegram_admin
    _, _, gateway = admin_api

    async def check_worker():
        job = await svc.store.claim()
        assert job and not authorize(Message.model_validate(job["payload"]), svc.s)
        await svc.process(job)
        assert not gateway.calls
        assert not await svc.store.one("SELECT 1 FROM outbox")

    async with _connection(plugin, svc):
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        assert await plugin._process_poll_batch([_update(10, FRIEND_UID)]) == (11, False)
        assert (await admin.delete(_CONFIG_URL)).json()["pushed"]
        assert not plugin._private_allowed(FRIEND_UID)
        if not reconnect:
            await check_worker()
    if reconnect:
        async with _connection(plugin, svc):
            await check_worker()


async def test_unbound_local_contact_remains_an_ordinary_chat(telegram_admin):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert await plugin._process_poll_batch([_update(10)]) == (11, False)
        msg = Message.model_validate((await svc.store.claim())["payload"])
        assert authorize(msg, svc.s) and not bound_owner(msg, svc.s)
        before = (await admin.get(_CONFIG_URL)).json()
        assert before["source"] == "env" and before["config"]["private_mode"] == "owner_only"
        assert before["owner_configured"] is False
        assert before["owner_bot_matches"] is None and before["plugin_contact_configured"]
        after = (await admin.put(_CONFIG_URL, json=before["config"])).json()
        assert after["pushed"] and after["source"] == "admin"
        assert not after["owner_configured"] and after["plugin_contact_configured"]
        assert not authorize(msg, svc.s)
        assert await plugin._process_poll_batch([_update(11)]) == (12, False)
        assert await svc.store.claim() is None
        # Changing the kernel binding cannot turn this Bot into a different Bot.
        svc.s.social_owner_bindings["telegram"] = OwnerBinding(
            bot_id=str(int(BOT_ID) + 1), user_id=OWNER_UID
        )
        mismatch = (await admin.get(_CONFIG_URL)).json()
        assert mismatch["owner_configured"] and mismatch["owner_bot_matches"] is False
        assert mismatch["bot_id"] == BOT_ID and not bound_owner(msg, svc.s)


@pytest.mark.parametrize("lose_result", [False, True])
async def test_reset_status_admits_local_contact_before_or_without_rpc_result(
    telegram_admin, lose_result
):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        applied, resume = asyncio.Event(), asyncio.Event()
        update = plugin.client._rpc_handlers["config.update"]

        async def delayed_result(params):
            result = await update(params)
            applied.set()
            await resume.wait()
            return result

        plugin.client.register_rpc("config.update", delayed_result)
        if lose_result:
            svc.plugin_bus.rpc_timeout = 0.15
        reset = asyncio.create_task(admin.delete(_CONFIG_URL))
        try:
            await asyncio.wait_for(applied.wait(), 2)
            assert plugin._config_source == "env" and not plugin._private_allowed(FRIEND_UID)
            assert not reset.done()
            assert await plugin._process_poll_batch([_update(10)]) == (11, False)
            if lose_result:
                await asyncio.wait_for(reset, 2)
                assert (await admin.get(_CONFIG_URL)).json()["pushed"] is True
        finally:
            resume.set()
            await reset
        assert await plugin._process_poll_batch([_update(11), _update(12, FRIEND_UID)]) == (
            13,
            False,
        )
        for _ in range(2):
            job = await svc.store.claim()
            assert job is not None
            msg = Message.model_validate(job["payload"])
            assert msg.user_id == OWNER_UID
            assert authorize(msg, svc.s) and not bound_owner(msg, svc.s)
            await svc.store.finish(job["id"])
        assert await svc.store.claim() is None
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert await plugin._process_poll_batch([_update(13), _update(14, FRIEND_UID)]) == (
            15,
            False,
        )
        assert (await svc.store.claim())["payload"]["user_id"] == OWNER_UID
        assert (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0] == 3


@pytest.mark.parametrize("change", ["none", "owner", "bot"])
async def test_reconnected_work_checks_current_bot_and_unbound_contact(
    telegram_admin, admin_api, change
):
    plugin, svc, _ = telegram_admin
    _, _, gateway = admin_api
    async with _connection(plugin, svc):
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        assert await plugin._process_poll_batch([_update(10)]) == (11, False)

    new_bot = str(int(BOT_ID) + 1) if change == "bot" else BOT_ID
    api = _FakeTelegramApi()

    async def get_me():
        return {"id": int(new_bot), "is_bot": True}

    api.get_me = get_me
    other = TelegramPlugin(
        ws_url=plugin.client.config.ws_url,
        token=plugin.client.config.token,
        bot_token=BOT_TOKEN,
        owner_user_id=FRIEND_UID if change == "owner" else OWNER_UID,
        api=api,
        enable_polling=False,
    )
    try:
        async with _connection(other, svc):
            proxy = svc.modules.get("telegram")
            await _wait_until(lambda: proxy.status_dict().get("bot_id") == new_bot)
            job = await svc.store.claim()
            msg = Message.model_validate(job["payload"])
            assert not bound_owner(msg, svc.s)
            assert authorize(msg, svc.s) == (change == "none")
            if change != "none":
                await svc.process(job)
                assert not gateway.calls and not await svc.store.claim_reply()
    finally:
        await other.close()


@pytest.mark.parametrize("login", ["same", "different", "legacy", "different_in_place"])
async def test_poll_offset_only_resumes_for_its_verified_bot(telegram_admin, login):
    plugin, svc, _ = telegram_admin
    polling = asyncio.Event()
    first = _update(5000)

    async def old_poll(*, offset, **kwargs):
        if offset is None:
            return [first]
        assert offset == 5001
        polling.set()
        await asyncio.Event().wait()

    plugin.api.get_updates = old_poll
    plugin.enable_polling = True
    async with _connection(plugin, svc):
        await asyncio.wait_for(polling.wait(), 2)
        assert await plugin.client.state_get("tg_update_offset") == {
            "bot_id": BOT_ID,
            "offset": 5001,
        }
        if login == "legacy":
            await plugin.client.state_set("tg_update_offset", 5001)

    old_poll_task = plugin._poll_task
    current = plugin
    if login != "different_in_place":
        await plugin.close()
        current = TelegramPlugin(
            ws_url=plugin.client.config.ws_url,
            token=plugin.client.config.token,
            bot_token=BOT_TOKEN,
            owner_user_id=OWNER_UID,
            api=_FakeTelegramApi(),
        )
    changed = login in {"different", "different_in_place"}
    bot_id = str(int(BOT_ID) + 1) if changed else BOT_ID
    next_update = 401 if changed else 5001
    offsets = []

    async def get_me():
        return {"id": int(bot_id), "is_bot": True}

    async def poll(*, offset, **kwargs):
        offsets.append(offset)
        if len(offsets) == 1:
            # An unconfirmed repeat after a legacy upgrade must deduplicate.
            return ([first] if login == "legacy" else []) + [_update(next_update)]
        await asyncio.Event().wait()

    current.api.get_me = get_me
    current.api.get_updates = poll
    try:
        async with _connection(current, svc):
            await _wait_until(lambda: len(offsets) == 2)
            assert old_poll_task.cancelled()
            assert offsets == [5001 if login == "same" else None, next_update + 1]
            assert await current.client.state_get("tg_update_offset") == {
                "bot_id": bot_id,
                "offset": next_update + 1,
            }
            rows = await svc.store.all("SELECT id,payload FROM jobs ORDER BY rowid")
            messages = [svc.store.vault.open(row["id"], row["payload"]) for row in rows]
            assert [(m["bot_id"], m["event_id"]) for m in messages] == [
                (BOT_ID, "5100"),
                (bot_id, str(next_update + 100)),
            ]
    finally:
        await current.close()


@pytest.mark.parametrize("stage", ["job", "outbox"])
@pytest.mark.parametrize("switch_bot", [False, True])
async def test_reconnected_socket_waits_for_current_identity(telegram_admin, stage, switch_bot):
    plugin, svc, admin = telegram_admin
    store = svc.store
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        if switch_bot:
            # Exercise both SDK hello replay and the admission-time config response.
            assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        sender = FRIEND_UID if switch_bot else OWNER_UID
        assert await plugin._process_poll_batch([_update(10, sender)]) == (11, False)
        if stage == "outbox":
            job = await store.claim()
            await store.enqueue_reply(job["id"], Message.model_validate(job["payload"]), "hello")
            await store.finish(job["id"])
    started, ready = asyncio.Event(), asyncio.Event()
    bot_id = str(int(BOT_ID) + 1) if switch_bot else BOT_ID

    async def delayed_me():
        started.set()
        await ready.wait()
        return {"id": int(bot_id), "is_bot": True}

    plugin.api.get_me = delayed_me
    params = {
        "platform": "telegram",
        "bot_id": BOT_ID,
        "kind": "private",
        "user_id": sender,
        "conversation_id": sender,
        "text": "hello",
    }
    async with _connection(plugin, svc):
        await asyncio.wait_for(started.wait(), 2)
        if switch_bot:
            assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        proxy = svc.plugin_bus.get_chat_proxy("telegram")
        assert not proxy.chat_connected("telegram")
        assert await store.claim() is None
        assert not await svc.deliver_once()
        with pytest.raises(PluginRpcError, match="delivery_not_authorized"):
            await plugin._handle_chat_delivery(params)
        assert not plugin.api.sent_messages
        store.job_wakeup.clear()
        store.reply_wakeup.clear()
        ready.set()
        await asyncio.wait_for(store.job_wakeup.wait(), 2)
        await asyncio.wait_for(store.reply_wakeup.wait(), 2)
        assert proxy.chat_connected("telegram") and proxy.status_dict()["bot_id"] == bot_id
        if stage == "job":
            job = await store.claim()
            assert authorize(Message.model_validate(job["payload"]), svc.s) == (not switch_bot)
        else:
            assert await svc.deliver_once()
            assert len(plugin.api.sent_messages) == (0 if switch_bot else 1)
        if switch_bot:
            with pytest.raises(PluginRpcError, match="delivery_not_authorized"):
                await plugin._handle_chat_delivery(params)
            assert not plugin.api.sent_messages


@pytest.mark.parametrize("stage", ["job", "outbox"])
async def test_accepted_work_waits_for_reconnect_without_blocking_qq(
    telegram_admin, admin_api, stage, message
):
    plugin, svc, admin = telegram_admin
    _, _, gateway = admin_api
    store = svc.store
    update = _update(10, FRIEND_UID)
    async with _connection(plugin, svc):
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        assert await plugin._process_poll_batch([update]) == (11, False)
        if stage == "outbox":
            job = await store.claim()
            await store.enqueue_reply(job["id"], Message.model_validate(job["payload"]), "hello")
            await store.finish(job["id"])

    claim = store.claim if stage == "job" else store.claim_reply
    assert await claim() is None
    async with _connection(plugin, svc, pause_at="config.update") as resume:
        assert await claim() is None
        assert await store.admit(message) == "accepted"
        qq = await store.claim()
        assert qq["payload"]["platform"] == message.platform
        await store.enqueue_reply(qq["id"], message, "qq")
        await store.finish(qq["id"])
        assert (await store.claim_reply())["id"] == qq["id"]
        await store.finish_reply(qq["id"], "sent")
        assert not gateway.calls and not plugin.api.sent_messages
        store.job_wakeup.clear()
        store.reply_wakeup.clear()
        resume.set()
        assert await plugin.client.wait_connected(timeout=2)
        await asyncio.wait_for(store.job_wakeup.wait(), 1)
        await asyncio.wait_for(store.reply_wakeup.wait(), 1)
        if stage == "job":
            job = await store.claim()
            assert job["payload"]["user_id"] == FRIEND_UID
            assert authorize(Message.model_validate(job["payload"]), svc.s)
            await store.enqueue_reply(job["id"], Message.model_validate(job["payload"]), "hello")
            await store.finish(job["id"])
        assert await svc.deliver_once()
        assert [v["text"] for v in plugin.api.sent_messages] == ["hello"]
        assert await plugin._process_poll_batch([update]) == (11, False)
        assert not await store.claim()
        assert not await store.claim_reply()


@pytest.mark.parametrize("reset", [False, True])
async def test_config_during_identity_publication_keeps_chat_ready(telegram_admin, reset):
    plugin, svc, admin = telegram_admin
    if reset:
        assert not (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
    publishing, applying = asyncio.Event(), asyncio.Event()
    get_me = plugin.api.get_me
    update = plugin.client._rpc_handlers["config.update"]

    async def delayed_publication():
        me = await get_me()
        # Hold the SDK writer after getMe while an admin change reaches the plugin.
        await plugin.client._send_lock.acquire()
        publishing.set()
        return me

    async def config_update(params):
        if publishing.is_set():
            applying.set()
        return await update(params)

    plugin.api.get_me = delayed_publication
    plugin.client.register_rpc("config.update", config_update)
    async with _connection(plugin, svc):
        await asyncio.wait_for(publishing.wait(), 2)
        change = asyncio.create_task(
            admin.delete(_CONFIG_URL) if reset else admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)
        )
        try:
            await asyncio.wait_for(applying.wait(), 2)
            assert not plugin._can_poll()
            assert "telegram" in svc.plugin_bus.paused_chat_platforms()
        finally:
            plugin.client._send_lock.release()
        # A poll from the preceding session can finish on the very next loop
        # turn, when identity is published but config.update is still queued.
        sender = OWNER_UID if reset else FRIEND_UID
        polled = asyncio.create_task(plugin._process_poll_batch([_update(10, sender)]))
        assert (await change).json()["pushed"]
        await _wait_until(plugin._can_poll)
        assert await polled == (11, False)
        assert svc.plugin_bus.get_chat_proxy("telegram").chat_connected("telegram")
        job = await svc.store.claim()
        assert job and job["payload"]["user_id"] == sender


async def test_failed_identity_publication_retries_before_polling(telegram_admin, monkeypatch):
    plugin, svc, _ = telegram_admin
    push = plugin.client.push_status
    failed = asyncio.Event()
    plugin._reconnect_min = 0.05

    async def fail_once(*args, **kwargs):
        if not failed.is_set():
            failed.set()
            raise OSError("lost status")
        await push(*args, **kwargs)

    monkeypatch.setattr(plugin.client, "push_status", fail_once)
    async with _connection(plugin, svc):
        await asyncio.wait_for(failed.wait(), 2)
        assert not plugin._can_poll()
        assert "telegram" in svc.plugin_bus.paused_chat_platforms()
        await _wait_until(plugin._can_poll)
        assert await plugin._process_poll_batch([_update(10)]) == (11, False)
        assert (await svc.store.claim())["payload"]["event_id"] == "110"


@pytest.mark.parametrize("age", [899, 1200, 1800, 1801])
async def test_telegram_group_photo_history_window(telegram_admin, monkeypatch, age):
    plugin, svc, admin = telegram_admin
    now = float(int(time.time()))
    monkeypatch.setattr(time, "time", lambda: now)
    plugin.clock = lambda: now
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert (await admin.put(_CONFIG_URL, json={"allowed_groups": [GROUP_ID]})).json()["pushed"]
        svc.s.group_policies[f"telegram:{GROUP_ID}"] = "at_only"
        plugin.api.files["photo"] = (_make_png_bytes(), "photo.png")
        chat = {"id": int(GROUP_ID), "type": "supergroup"}
        photo = _update(10)
        photo["message"].pop("text")
        photo["message"].update(
            chat=chat, photo=[{"file_id": "photo", "width": 200, "height": 200}]
        )
        assert await plugin._process_poll_batch([photo]) == (11, False)
        assert not await svc.store.claim()
        now += age
        msg = _update(11)
        mention = "@" + plugin.bot_username
        msg["message"].update(
            chat=chat,
            text=f"{mention} 你帮我看看刚才那张图",
            entities=[{"type": "mention", "offset": 0, "length": len(mention)}],
        )
        received = []

        async def generate(payload, *args, **kwargs):
            received.append(len(kwargs.get("images") or []))
            return _chat_actions_json()

        svc.ai.generate = generate
        assert await plugin._process_poll_batch([msg]) == (12, False)
        job = await svc.store.claim()
        hot = svc.hot.recent_with_images(Message.model_validate(job["payload"]))
        assert len(hot) == int(age <= 1800)
        assert await plugin._media_grants.allows("image", "photo") == (age <= 1800)
        assert not await plugin._media_grants.allows("file", "photo")
        restored = MediaGrants(plugin.client, BOT_ID, lambda: now)
        assert await restored.allows("image", "photo") == (age < 900)
        await svc.process(job)
        assert received == [int(age <= 1800)]


@pytest.mark.parametrize("same_bot", [True, False])
async def test_acked_attachment_after_telegram_process_restart(telegram_admin, same_bot):
    plugin, svc, _ = telegram_admin
    now = time.time()
    plugin.clock = lambda: now
    files = {"TG_notes_1": (b"offline text", "notes.txt"), "other": (b"x", "other.txt")}
    plugin.api.files = files
    plugin.enable_polling = True
    confirmed = asyncio.Event()

    async def poll(*, offset, **kwargs):
        if offset is None:
            return [_document_update()]
        assert offset == 11
        confirmed.set()
        await asyncio.Event().wait()

    plugin.api.get_updates = poll
    async with _connection(plugin, svc):
        await asyncio.wait_for(confirmed.wait(), 2)
        saved = await plugin.client.state_get("tg_media_grants")
        assert saved["bot_id"] == BOT_ID and len(saved["expires"]) == 1
        assert all(s not in json.dumps(saved) for s in ("TG_notes_1", "notes.txt", "offline"))
    await plugin.close()
    assert await svc.store.claim() is None

    api = _FakeTelegramApi(files)
    bot_id = BOT_ID if same_bot else str(int(BOT_ID) + 1)

    async def get_me():
        return {"id": int(bot_id), "is_bot": True}

    api.get_me = get_me
    restored = TelegramPlugin(
        ws_url=plugin.client.config.ws_url,
        token=plugin.client.config.token,
        bot_token=BOT_TOKEN,
        owner_user_id=OWNER_UID,
        api=api,
        clock=lambda: now,
        enable_polling=False,
    )
    try:
        async with _connection(restored, svc):
            proxy = svc.plugin_bus.get_chat_proxy("telegram")
            await _wait_until(lambda: proxy.status_dict().get("bot_id") == bot_id)
            job = await svc.store.claim()
            msg = Message.model_validate(job["payload"])
            assert authorize(msg, svc.s) == same_bot
            ref = msg.files[0]
            assert not restored._media_registry
            if same_bot:
                loaded = await svc.files.read_one(ref, msg, svc.store.subject(msg))
                assert loaded.content == "offline text"
            for kind, ident in (("audio", ref.file_id), ("file", "plugin_media:telegram:other")):
                with pytest.raises(Rejected, match="media_not_found"):
                    await svc.plugin_bus.fetch_plugin_media(ident, kind=kind, max_bytes=100)
            if same_bot:
                now += 901
            with pytest.raises(Rejected, match="media_not_found"):
                await svc.plugin_bus.fetch_plugin_media(ref.file_id, kind="file", max_bytes=100)
    finally:
        await restored.close()


@pytest.mark.parametrize("committed", [True, False])
async def test_media_grant_write_failure_keeps_poll_retryable(
    telegram_admin, monkeypatch, committed
):
    plugin, svc, _ = telegram_admin
    state_set = plugin.client.state_set
    attempts = 0

    async def save(key, value):
        nonlocal attempts
        if key == "tg_media_grants":
            attempts += 1
            if attempts == 1:
                if committed:
                    await state_set(key, value)
                raise PluginRpcError("plugin_rpc_timeout")
        await state_set(key, value)

    monkeypatch.setattr(plugin.client, "state_set", save)
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        batch = [_document_update(), _update(11)]
        assert await plugin._process_poll_batch(batch) == (None, True)
        assert not await svc.store.one("SELECT 1 FROM jobs")
        assert not plugin._rx_count
        assert await plugin._process_poll_batch(batch) == (12, False)
        assert attempts == 2 and plugin._rx_count == 2
        assert (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0] == 2


async def test_media_grant_reset_during_write_rechecks_contact(telegram_admin, monkeypatch):
    plugin, svc, admin = telegram_admin
    started, release = asyncio.Event(), asyncio.Event()
    state_set = plugin.client.state_set

    async def save(key, value):
        started.set()
        await release.wait()
        await state_set(key, value)

    monkeypatch.setattr(plugin.client, "state_set", save)
    async with _connection(plugin, svc):
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        updates = [_document_update(FRIEND_UID)]
        batch = asyncio.create_task(plugin._process_poll_batch(updates))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert (await admin.delete(_CONFIG_URL)).json()["pushed"]
        finally:
            release.set()
        assert await batch == (None, True)
        assert await plugin._process_poll_batch(updates) == (11, False)
        assert not await svc.store.one("SELECT 1 FROM jobs")


async def test_media_grants_bounded_and_corruption_fails_closed(telegram_admin, monkeypatch):
    plugin, svc, _ = telegram_admin
    now = 1_800_000_000
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        key = "tg_media_grants"
        client = plugin.client
        grants = MediaGrants(client, BOT_ID, lambda: now)
        await grants.remember({"images": [{"file": f"photo{i}"} for i in range(193)]})
        saved = await client.state_get(key)
        assert len(saved["expires"]) == 192 and len(json.dumps(saved).encode()) <= 16_384
        restored = MediaGrants(client, BOT_ID, lambda: now)
        assert not await restored.allows("image", "photo0")
        assert await restored.allows("image", "photo192")
        await grants.remember({"images": [{"file": "photo0"}]})
        assert await MediaGrants(client, BOT_ID, lambda: now).allows("image", "photo0")
        # A copied grant cannot extend its own UTC deadline or change media type.
        for end in (True, "invalid", now, now + 901):
            saved["expires"] = dict.fromkeys(saved["expires"], end)
            await client.state_set(key, saved)
            assert not await MediaGrants(client, BOT_ID, lambda: now).allows("image", "photo192")

        async def broken_read(name):
            assert name == key
            raise PluginRpcError("state_corrupt")

        monkeypatch.setattr(client, "state_get", broken_read)
        assert await plugin._process_poll_batch([_update(9)]) == (10, False)
        assert await plugin._process_poll_batch([_document_update()]) == (11, False)
        assert (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0] == 2


@pytest.mark.sqlite_durable
async def test_kernel_restart_waits_for_bootstrap_and_resumes_pending_message(settings):
    def app():
        return create_app(
            settings.model_copy(), gateway_factory=lambda *_: FakeGateway(), start_workers=False
        )

    first = app()
    async with first.router.lifespan_context(first):
        svc = first.state.service
        plugin, bridge, runner = await _start_connected_plugin(
            svc, svc.plugin_bus, _FakeTelegramApi()
        )
        try:
            token = plugin.client.config.token
            assert await plugin._process_poll_batch([_update(10)]) == (11, False)
        finally:
            await _stop_connected_plugin(plugin, bridge, runner)
        await svc.plugin_bus.update_plugin("telegram", display_name="TG")

    second = app()
    async with second.router.lifespan_context(second):
        svc = second.state.service
        assert await svc.store.claim() is None
        started, ready = asyncio.Event(), asyncio.Event()
        api = _FakeTelegramApi()
        get_me = api.get_me

        async def delayed_me():
            started.set()
            await ready.wait()
            return await get_me()

        api.get_me = delayed_me
        plugin = TelegramPlugin(
            ws_url="ws://127.0.0.1:12141/ws/plugin",
            token=token,
            bot_token=BOT_TOKEN,
            owner_user_id=OWNER_UID,
            api=api,
            enable_polling=False,
        )
        try:
            async with _connection(plugin, svc):
                await asyncio.wait_for(started.wait(), 2)
                assert await svc.store.claim() is None
                svc.store.job_wakeup.clear()
                ready.set()
                await asyncio.wait_for(svc.store.job_wakeup.wait(), 2)
                job = await svc.store.claim()
                assert job["payload"]["user_id"] == OWNER_UID
                assert authorize(Message.model_validate(job["payload"]), svc.s)
        finally:
            await plugin.close()


@pytest.fixture
async def interrupted_owner_delivery(settings, monkeypatch):
    async def interrupted(*args, **kwargs):
        raise InterruptedError("interrupted after receipt commit")

    app = _owner_app(settings)
    async with app.router.lifespan_context(app):
        svc = app.state.service
        dm = svc.proactive
        async with _telegram_plugin(svc) as plugin, _connection(plugin, svc):
            await _wait_until(dm.connected)
            key = await dm.enqueue("patrol", "confirmed once")
            monkeypatch.setattr(svc.sessions, "remember_assistant", interrupted)
            with pytest.raises(InterruptedError):
                await dm.deliver_once()
            assert await dm.delivery_status(key) == "delivered"
            assert len(plugin.api.sent_messages) == 1
            pending = await dm.enqueue("patrol", "short lived", expires=dm.clock() + 30)
            return key, pending, plugin.client.config.token, dm.target()


@pytest.mark.sqlite_durable
async def test_confirmed_owner_dm_restarts_offline_and_repairs_only_matching_bot(
    settings, interrupted_owner_delivery, monkeypatch
):
    key, pending, token, target = interrupted_owner_delivery
    app = _owner_app(settings)
    async with app.router.lifespan_context(app):
        svc = app.state.service
        dm = svc.proactive
        assert not dm.configured
        later = dm.clock() + 31
        with monkeypatch.context() as patch:
            patch.setattr(dm, "clock", lambda: later)
            assert not await dm.deliver_once()
        assert await dm.delivery_status(pending) == "expired"
        assert await dm.delivery_status(key) == "delivered"

        async def other_bot():
            return {"id": int(BOT_ID) + 1, "is_bot": True}

        async with _telegram_plugin(svc, token=token) as plugin:
            with monkeypatch.context() as patch:
                patch.setattr(plugin.api, "get_me", other_bot)
                async with _connection(plugin, svc):
                    await _wait_until(dm.connected)
                    assert not await dm.deliver_once()
                    assert await dm.delivery_status(key) == "delivered"
                    assert not (await svc.sessions.snapshot(target))["recent_messages"]
            async with _connection(plugin, svc):
                await _wait_until(dm.connected)
                assert not await dm.deliver_once()
                assert await dm.delivery_status(key) == "sent"
                assert not await dm.deliver_once()
                history = (await svc.sessions.snapshot(target))["recent_messages"]
                assert [m["text"] for m in history] == ["confirmed once"]
            assert not plugin.api.sent_messages


@pytest.mark.sqlite_durable
async def test_confirmed_owner_dm_restart_discards_previous_binding(
    settings, interrupted_owner_delivery
):
    key, _, _, target = interrupted_owner_delivery
    app = _owner_app(settings, owner=FRIEND_UID)
    async with app.router.lifespan_context(app):
        svc = app.state.service
        row = await svc.store.one(
            "SELECT status,reason,payload,receipt FROM pending_owner_dms WHERE id=?", (key,)
        )
        assert tuple(row) == ("sent", "owner_changed", None, None)
        assert not (await svc.sessions.snapshot(target))["recent_messages"]


@pytest.mark.parametrize("switch_bot", [False, True])
async def test_owner_dm_waits_for_reconnected_identity(telegram_owner, switch_bot):
    plugin, svc = telegram_owner
    dm = svc.proactive
    async with _connection(plugin, svc):
        await _wait_until(dm.connected)
        key = await dm.enqueue("patrol", "offline patrol")
    assert not dm.configured and not dm.delivery_enabled
    with pytest.raises(Rejected, match="disabled"):
        await dm.enqueue("patrol", "new while offline")
    await dm.expire_and_disable()
    assert not await dm.deliver_once()
    assert await dm.delivery_status(key) == "pending"
    ready = asyncio.Event()

    async def delayed_me():
        await ready.wait()
        return {"id": int(BOT_ID) + int(switch_bot), "is_bot": True}

    plugin.api.get_me = delayed_me
    async with _connection(plugin, svc):
        await _wait_until(lambda: svc.plugin_bus.get_chat_proxy("telegram") is not None)
        assert not dm.connected() and not await dm.deliver_once()
        assert await dm.delivery_status(key) == "pending"
        assert not plugin.api.sent_messages
        dm.wakeup.clear()
        ready.set()
        await asyncio.wait_for(dm.wakeup.wait(), 2)
        assert dm.connected()
        assert await dm.deliver_once() is (not switch_bot)
        assert not await dm.deliver_once()
        row = await svc.store.one("SELECT status,payload FROM pending_owner_dms WHERE id=?", (key,))
        assert tuple(row) == ("cancelled" if switch_bot else "sent", None)
        assert [(m["chat_id"], m["text"]) for m in plugin.api.sent_messages] == (
            [] if switch_bot else [(OWNER_UID, "offline patrol")]
        )


@pytest.mark.parametrize(
    "reason", ["expired", "policy", "binding", "module", "disabled", "deleted", "scope_removed"]
)
async def test_owner_dm_offline_expiry_and_revocation(telegram_owner, reason):
    plugin, svc = telegram_owner
    dm = svc.proactive
    async with _connection(plugin, svc):
        await _wait_until(dm.connected)
        key = await dm.enqueue("patrol", "pending patrol")
        if reason == "module":
            module = svc.modules.get("telegram")
            await svc.life_engine.set_module_enabled(module, False)
            await svc.life_engine.set_module_enabled(module, True)
    if reason == "expired":
        now = dm.clock()
        dm.clock = lambda: now + 43200
    elif reason == "policy":
        await svc.life_engine.set_config({"owner_delivery_enabled": False})
    elif reason == "binding":
        svc.s.social_owner_bindings["telegram"] = OwnerBinding(bot_id=BOT_ID, user_id=FRIEND_UID)
    elif reason == "deleted":
        await svc.plugin_bus.delete_plugin("telegram")
    elif reason == "scope_removed":
        await svc.plugin_bus.update_plugin("telegram", scopes=["sensors"])
    elif reason == "disabled":
        await svc.plugin_bus.update_plugin("telegram", enabled=False)
        await svc.plugin_bus.update_plugin("telegram", enabled=True)
    if reason in {"module", "disabled", "deleted", "scope_removed"}:
        # Restoring a grant before the next worker iteration cannot revive old work.
        assert await dm.delivery_status(key) == "cancelled"
    assert not await dm.deliver_once()
    row = await svc.store.one("SELECT status,payload FROM pending_owner_dms WHERE id=?", (key,))
    assert tuple(row) == ("expired" if reason == "expired" else "cancelled", None)
    assert not plugin.api.sent_messages


@pytest.mark.parametrize("stage", ["read_epoch", "commit_sending"])
async def test_owner_dm_disconnect_before_submission_keeps_pending(
    telegram_owner, monkeypatch, stage
):
    plugin, svc = telegram_owner
    dm = svc.proactive
    reading, resume = asyncio.Event(), asyncio.Event()
    current_epoch = svc.sessions.current_epoch

    async def delayed_epoch(target):
        reading.set()
        await resume.wait()
        return await current_epoch(target)

    commit = svc.store.db.commit

    async def delayed_commit():
        await commit()
        if reading.is_set():
            return
        row = await svc.store.one("SELECT status FROM pending_owner_dms WHERE id=?", (key,))
        if row and row[0] == "sending":
            reading.set()
            await _wait_until(lambda: session.closed or not session.ready)

    async with asyncio.TaskGroup() as tasks:
        async with _connection(plugin, svc):
            await _wait_until(dm.connected)
            key = await dm.enqueue("patrol", "not submitted")
            session = svc.plugin_bus.get_chat_proxy("telegram")._session
            if stage == "read_epoch":
                monkeypatch.setattr(svc.sessions, "current_epoch", delayed_epoch)
            else:
                monkeypatch.setattr(svc.store.db, "commit", delayed_commit)
            delivery = tasks.create_task(dm.deliver_once())
            await asyncio.wait_for(reading.wait(), 2)
        resume.set()
    assert not delivery.result()
    assert await dm.delivery_status(key) == "pending"
    assert not plugin.api.sent_messages
    async with _connection(plugin, svc):
        await _wait_until(dm.connected)
        assert await dm.deliver_once()
        assert await dm.delivery_status(key) == "sent"
        assert len(plugin.api.sent_messages) == 1


@pytest.mark.parametrize("immediate_followup", [False, True])
async def test_disconnect_after_digest_ack_repairs_memory_without_resending(
    settings, monkeypatch, immediate_followup
):
    app = _owner_app(settings.model_copy(update={"daily_digest_enabled": True}))
    async with app.router.lifespan_context(app):
        svc = app.state.service
        dm = svc.proactive
        now = datetime(2026, 11, 26, 14, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        dm.clock = lambda: now
        svc.life_engine = LifeEngine(svc, clock=dm.clock)
        await svc.life_engine.initialize()
        await dm.initialize()
        async with asyncio.timeout(7), _telegram_plugin(svc) as plugin:
            acked, resume = asyncio.Event(), asyncio.Event()
            async with asyncio.TaskGroup() as tasks:
                async with _connection(plugin, svc):
                    await _wait_until(dm.connected)
                    queued = await dm.prepare_digest()
                    assert queued["status"] == "queued"
                    proxy = svc.modules.get("telegram")
                    send = proxy.send_chat

                    async def pause_after_ack(*args, **kwargs):
                        result = await send(*args, **kwargs)
                        acked.set()
                        await resume.wait()
                        return result

                    monkeypatch.setattr(proxy, "send_chat", pause_after_ack)
                    delivery = tasks.create_task(dm.deliver_once())
                    await acked.wait()
                resume.set()
            assert delivery.result()
            assert await dm.delivery_status(queued["id"]) == "delivered"
            async with _connection(plugin, svc):
                await _wait_until(dm.connected)
                if immediate_followup:
                    assert await plugin._process_poll_batch([_update(41)]) == (42, False)
                    await svc.process(await svc.store.claim())
                    latest = [data for kind, data, *_ in svc.ai.calls if kind == "generate"][-1]
                    assert latest["recent_messages"][0]["role"] == "assistant"
                    assert (
                        latest["recent_messages"][0]["text"] == plugin.api.sent_messages[0]["text"]
                    )
                    assert await dm.delivery_status(queued["id"]) == "sent"
                await dm.deliver_once()
                assert await dm.delivery_status(queued["id"]) == "sent"
                assert len(plugin.api.sent_messages) == 1


@pytest.mark.parametrize("stage", ["claim", "generation", "enqueue"])
async def test_disable_invalidates_inflight_message_even_after_reenable(
    telegram_owner, monkeypatch, stage
):
    plugin, svc = telegram_owner
    entered, resume = asyncio.Event(), asyncio.Event()
    enqueue = svc.store.enqueue_reply

    async def generate(*args, **kwargs):
        if stage == "generation":
            entered.set()
            await resume.wait()
        return _chat_actions_json(bubbles=["test response"])

    async def delayed_enqueue(*args, **kwargs):
        if stage == "enqueue":
            entered.set()
            await resume.wait()
        return await enqueue(*args, **kwargs)

    monkeypatch.setattr(svc.ai, "generate", generate)
    monkeypatch.setattr(svc.store, "enqueue_reply", delayed_enqueue)
    async with asyncio.timeout(6), _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        module = svc.modules.get("telegram")
        assert await plugin._process_poll_batch([_update(11)]) == (12, False)
        job = await svc.store.claim()
        async with asyncio.TaskGroup() as tasks:
            if stage != "claim":
                tasks.create_task(svc.process(job))
                await entered.wait()
            await svc.life_engine.set_module_enabled(module, False)
            await svc.life_engine.set_module_enabled(module, True)
            resume.set()
            if stage == "claim":
                await svc.process(job)
        await _wait_until(plugin._can_poll)
        assert (await svc.store.one("SELECT status FROM jobs WHERE id=?", (job["id"],)))[
            0
        ] == "cancelled"
        assert not await svc.store.one("SELECT 1 FROM outbox WHERE id=?", (job["id"],))
        assert not await svc.deliver_once() and not plugin.api.sent_messages
        assert await plugin._process_poll_batch([_update(12)]) == (13, False)
        await svc.process(await svc.store.claim())
        assert await svc.deliver_once()
        assert len(plugin.api.sent_messages) == 1


@pytest.mark.parametrize("batch", [False, True])
async def test_disconnect_waiting_for_owner_lock_restores_only_unstarted_job(telegram_owner, batch):
    plugin, svc = telegram_owner
    store = svc.store
    if batch:
        svc.s.group_debounce_seconds = svc.s.mention_debounce_seconds = 1.8
        svc.s.group_debounce_max_seconds = 3.5

    async def snapshot():
        return [
            tuple(row)
            for row in await store.all(
                "SELECT id,status,created,expires,payload IS NULL FROM jobs ORDER BY created,rowid"
            )
        ]

    async with asyncio.timeout(7), asyncio.TaskGroup() as tasks:
        async with svc.owner_dialogue_lock, _connection(plugin, svc):
            await _wait_until(plugin._can_poll)
            updates = [_update(28), _update(29)] if batch else [_update(29)]
            updates[-1]["message"]["date"] -= 7
            assert await plugin._process_poll_batch(updates) == (30, False)
            async with store.transaction():
                await store.db.execute("UPDATE group_debounce_batches SET ready_at=0")
            before = await snapshot()
            assert len(before) == len(updates)
            if batch:
                assert before[0][3] > before[1][3]
            job = await store.claim()
            tasks.create_task(svc.process(job))
            await _wait_until(lambda: job["scope"] in store.groups.active)
            assert await plugin._process_poll_batch([_update(30)]) == (31, False)
    paused = await snapshot()
    assert len(paused) == len(before) + 1 and paused[:-1] == before
    assert not await store.claim() and not svc.ai.calls
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        resumed = await store.claim()
        assert resumed["id"] == job["id"] and resumed["expires"] == job["expires"]
        assert resumed.get("batch_messages") == job.get("batch_messages")
        await svc.process(resumed)
        assert await svc.deliver_once()
        assert len(plugin.api.sent_messages) == 1


async def test_disconnect_rendering_group_card_retries_once(telegram_owner, monkeypatch):
    plugin, svc = telegram_owner
    entered, resume = asyncio.Event(), asyncio.Event()

    async def render(text):
        entered.set()
        await resume.wait()
        return "base64://" + base64.b64encode(_make_png_bytes()).decode()

    monkeypatch.setattr("hakimi.outgoing.render_card_async", render)
    async with asyncio.timeout(7), asyncio.TaskGroup() as tasks:
        async with _connection(plugin, svc):
            await _wait_until(plugin._can_poll)
            svc.s.group_policies[f"telegram:{GROUP_ID}"] = "at_only"
            assert await svc.modules.get("telegram").push_config({"allowed_groups": [GROUP_ID]})
            update = _update(33)
            update["message"].update(
                chat={"id": int(GROUP_ID), "type": "supergroup"},
                text=f"@{plugin.bot_username} 请做个表格",
                entities=[{"type": "mention", "offset": 0, "length": len(plugin.bot_username) + 1}],
            )
            assert await plugin._process_poll_batch([update]) == (34, False)
            job = await svc.store.claim()
            msg = Message.model_validate(job["payload"])
            table = "| 物料 | 数量 |\n| --- | --- |\n| 苹果 | 2 |"
            await svc.store.enqueue_reply(
                job["id"],
                msg,
                table,
                session_epoch=await svc.sessions.current_epoch(msg),
                actions={"bubbles": [table], "anchor": {}, "sticker": {}},
            )
            await svc.store.finish(job["id"])
            tasks.create_task(svc.deliver_once())
            await entered.wait()
        resume.set()
    assert not plugin.api.sent_photos and not plugin.api.sent_messages
    assert (await svc.store.one("SELECT status FROM outbox WHERE id=?", (job["id"],)))[
        0
    ] == "pending"
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert await svc.modules.get("telegram").push_config({"allowed_groups": [GROUP_ID]})
        assert await svc.deliver_once()
        assert len(plugin.api.sent_photos) == 1 and not plugin.api.sent_messages
        assert not await svc.deliver_once()


async def _queue_owner_reply(plugin, svc, *, bubbles=None):
    assert await plugin._process_poll_batch([_update(11)]) == (12, False)
    job = await svc.store.claim()
    msg = Message.model_validate(job["payload"])
    await svc.store.enqueue_reply(
        job["id"],
        msg,
        " ".join(bubbles or ["hello"]),
        session_epoch=await svc.sessions.current_epoch(msg),
        actions={"bubbles": bubbles, "anchor": {}, "sticker": {}} if bubbles else None,
    )
    await svc.store.finish(job["id"])
    return job["id"]


async def test_disable_owner_delivery_while_waiting_for_socket(telegram_owner):
    plugin, svc = telegram_owner
    dm = svc.proactive
    async with asyncio.timeout(6), _connection(plugin, svc):
        await _wait_until(dm.connected)
        key = await dm.enqueue("patrol", "wait before submission")
        session = svc.plugin_bus.get_chat_proxy("telegram")._session
        async with asyncio.TaskGroup() as tasks, session.send_lock:
            delivery = tasks.create_task(dm.deliver_once())
            await _wait_until(
                lambda: any(p.method == "delivery.send" for p in session.pending.values())
            )
            await svc.life_engine.set_config({"owner_delivery_enabled": False})
            await dm.expire_and_disable()
        assert not delivery.result()
        assert await dm.delivery_status(key) == "cancelled"
        assert not plugin.api.sent_messages and not svc.plugin_bus.uncertain_deliveries


@pytest.mark.parametrize("actions", [False, True])
@pytest.mark.parametrize("change", ["none", "remove", "reset", "clear"])
async def test_live_chat_grant_at_socket_dispatch(telegram_admin, actions, change):
    plugin, svc, admin = telegram_admin
    async with asyncio.timeout(6), _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        assert await plugin._process_poll_batch([_update(11, FRIEND_UID)]) == (12, False)
        job = await svc.store.claim()
        msg = Message.model_validate(job["payload"])
        assert authorize(msg, svc.s)
        await svc.store.enqueue_reply(
            job["id"],
            msg,
            "reply",
            session_epoch=await svc.sessions.current_epoch(msg),
            actions={"bubbles": ["reply"], "anchor": {}, "sticker": {}} if actions else None,
        )
        await svc.store.finish(job["id"])
        session = svc.plugin_bus.get_chat_proxy("telegram")._session
        async with asyncio.TaskGroup() as tasks, session.send_lock:
            deliver = tasks.create_task(svc.deliver_once())
            await _wait_until(
                lambda: any(
                    p.method == "delivery.send" and not p.dispatched
                    for p in session.pending.values()
                )
            )
            if change in {"remove", "reset"}:
                update = tasks.create_task(
                    admin.delete(_CONFIG_URL)
                    if change == "reset"
                    else admin.put(_CONFIG_URL, json={"private_mode": "owner_only"})
                )
                await _wait_until(
                    lambda: any(p.method == "config.update" for p in session.pending.values())
                )
                assert not authorize(msg, svc.s)
            elif change == "clear":
                await svc.sessions.clear(msg)
            assert not plugin.api.sent_messages
        if change in {"remove", "reset"}:
            assert update.result().json()["pushed"]
        assert deliver.result() and not await svc.deliver_once()
        assert len(plugin.api.sent_messages) == int(change == "none")
        assert not svc.plugin_bus.uncertain_deliveries
        row = await svc.store.one("SELECT status FROM outbox WHERE id=?", (job["id"],))
        assert row[0] == ("sent" if change == "none" else "cancelled")


@pytest.mark.parametrize("change", ["none", "pause", "disable"])
async def test_hands_topic_grant_at_telegram_socket_dispatch(connected_telegram, change):
    from tests.test_hands_plugin import _connected_hands, _FakeHermesClient, _wait_bg

    plugin, _, svc = connected_telegram
    token, _ = await svc.plugin_bus.create_plugin("hands", "Hands", ["actions", "sensors"])
    async with (
        asyncio.timeout(8),
        _connected_hands(svc.proactive, token, _FakeHermesClient(), forward_events=True) as hands,
    ):
        session = svc.plugin_bus.get_chat_proxy("telegram")._session
        proxy = svc.modules.get("hands")
        topic = {"topic_key": "papers"}
        async with session.send_lock:
            result = await hands._handle_subscribe_topic_action(
                {
                    "origin": "owner_chat",
                    "reply_scope": f"telegram:{GROUP_ID}",
                    "arguments": {**topic, "goal": "追踪公开论文", "run_immediately": True},
                }
            )
            assert result["details"]["queued"]
            await _wait_bg(hands)
            await _wait_until(
                lambda: any(
                    p.method == "delivery.send" and not p.dispatched
                    for p in session.pending.values()
                )
            )
            if change == "pause":
                result = await proxy.call_custom_rpc(
                    "hands.topics.toggle", {**topic, "enabled": False}
                )
                assert result["ok"] and not hands.radar.topics["papers"].enabled
            elif change == "disable":
                await svc.life_engine.set_module_enabled(proxy, False)
                await _wait_until(lambda: not hands.client.module_enabled)
        await _wait_until(lambda: not svc.background_tasks)
        assert len(plugin.api.sent_messages) == int(change == "none")
        assert not svc.plugin_bus.uncertain_deliveries


@pytest.mark.parametrize("kind", ["image", "document"])
@pytest.mark.parametrize("revoke", [False, True])
async def test_hands_artifact_at_telegram_socket_dispatch(connected_telegram, kind, revoke):
    from hakimi.hands_bridge import _deliver_hands_artifacts
    from hakimi.social_speak import resolve_social_message

    plugin, _, svc = connected_telegram
    tg = svc.modules.get("telegram")
    session = tg._session
    current = True
    img = kind == "image"
    doc_sends = []

    async def send_document(*args, **kwargs):
        doc_sends.append(True)
        return "100"

    plugin.api.send_document = send_document

    async def fetch(*args, **kwargs):
        data = {
            "filename": "image.png" if img else "note.txt",
            "kind": kind,
            "mime_type": "image/png" if img else "text/plain",
        }
        return SimpleNamespace(data=data, blob=_make_png_bytes() if img else b"test")

    bus = SimpleNamespace(invoke_rpc_blob=fetch)
    message = resolve_social_message(
        svc, f"telegram:{GROUP_ID}", event_id="demo", created_at=time.time()
    )
    method = "delivery.send_media" if img else "delivery.send_document"
    async with asyncio.timeout(5), asyncio.TaskGroup() as jobs, session.send_lock:
        jobs.create_task(
            _deliver_hands_artifacts(
                svc, bus, message, [{"artifact_id": "artifact1", "kind": kind}], lambda: current
            )
        )
        await _wait_until(
            lambda: any(p.method == method and not p.dispatched for p in session.pending.values())
        )
        current = not revoke
    assert len(plugin.api.sent_photos) + len(doc_sends) == int(not revoke)
    assert not svc.plugin_bus.uncertain_deliveries


@pytest.mark.parametrize("kind", ["dm", "legacy", "actions"])
@pytest.mark.parametrize("cause", ["disconnect", "timeout", "revoke", "disable"])
async def test_unsubmitted_send_waiting_for_socket_obeys_revocation(
    telegram_owner, monkeypatch, kind, cause
):
    plugin, svc = telegram_owner
    dm = svc.proactive
    deliver = dm.deliver_once if kind == "dm" else svc.deliver_once
    ready = dm.connected if kind == "dm" else plugin._can_poll

    async def status():
        if kind == "dm":
            return await dm.delivery_status(key)
        return (await svc.store.one("SELECT status FROM outbox WHERE id=?", (key,)))[0]

    async with asyncio.timeout(6), asyncio.TaskGroup() as tasks:
        async with _connection(plugin, svc):
            await _wait_until(ready)
            if kind == "dm":
                key = await dm.enqueue("patrol", "wait for socket")
            else:
                key = await _queue_owner_reply(
                    plugin, svc, bubbles=["hello"] if kind == "actions" else None
                )
            session = svc.plugin_bus.get_chat_proxy("telegram")._session
            proxy = session.proxy
            if cause == "timeout":
                monkeypatch.setattr(svc.plugin_bus, "rpc_timeout", 0.1)
            await session.send_lock.acquire()
            delivery = tasks.create_task(deliver())
            if cause != "timeout":
                await _wait_until(
                    lambda: any(p.method == "delivery.send" for p in session.pending.values())
                )
                if cause == "revoke":
                    await svc.plugin_bus.update_plugin("telegram", enabled=False)
                    session.send_lock.release()
                elif cause == "disable":
                    switching = tasks.create_task(svc.life_engine.set_module_enabled(proxy, False))
                    await _wait_until(lambda: not proxy.enabled)
                    session.send_lock.release()
                    await switching
                    await delivery
                    await svc.life_engine.set_module_enabled(proxy, True)
            else:
                await delivery
                session.send_lock.release()
        if cause == "disconnect":
            session.send_lock.release()
    assert not plugin.api.sent_messages and not svc.plugin_bus.uncertain_deliveries
    revoked = cause in {"revoke", "disable"}
    assert await status() == ("cancelled" if revoked else "pending")
    if cause == "revoke":
        await svc.plugin_bus.update_plugin("telegram", enabled=True)
    async with _connection(plugin, svc):
        await _wait_until(ready)
        if not revoked:
            assert await deliver()
            assert await status() == "sent"
        assert not await deliver()
        assert len(plugin.api.sent_messages) == int(not revoked)


@pytest.mark.parametrize("kind", ["legacy", "legacy_epoch", "actions", "voice", "voice_blob"])
async def test_disconnect_during_local_reply_preparation(telegram_owner, monkeypatch, kind):
    plugin, svc = telegram_owner
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause():
        entered.set()
        await resume.wait()

    async with asyncio.timeout(6), asyncio.TaskGroup() as tasks:
        async with _connection(plugin, svc):
            await _wait_until(plugin._can_poll)
            if kind.startswith("voice"):

                async def synth(*args, **kwargs):
                    if kind == "voice":
                        await pause()
                    return SimpleNamespace(
                        audio_bytes=b"OggS"
                        + (b"x" * 350_000 if kind == "voice_blob" else b"-test"),
                        fmt="ogg_opus",
                        mime_type="audio/ogg",
                        duration_ms=320,
                    )

                voice = SimpleNamespace(
                    allowed_for_message=lambda m: True,
                    can_send_now=lambda *a, **kw: (True, ""),
                    synthesize=synth,
                    note_sent=lambda scope: None,
                )
                monkeypatch.setattr("hakimi.outgoing.service_voice_reply", lambda s: voice)
                assert await plugin._process_poll_batch([_update(11)]) == (12, False)
                job = await svc.store.claim()
                msg = Message.model_validate(job["payload"])
                key = job["id"]
                await svc.store.enqueue_reply(
                    key,
                    msg,
                    "",
                    session_epoch=await svc.sessions.current_epoch(msg),
                    actions={"bubbles": [], "voice_text": "hello", "anchor": {}, "sticker": {}},
                )
                await svc.store.finish(key)
                if kind == "voice_blob":
                    session = svc.plugin_bus.get_chat_proxy("telegram")._session
                    await session.send_lock.acquire()
            elif kind == "legacy_epoch":
                key = await _queue_owner_reply(plugin, svc)
                epoch = svc.sessions.current_epoch
                reads = 0

                async def delayed_epoch(*args, **kwargs):
                    nonlocal reads
                    reads += 1
                    if reads == 2:  # The final validator, after claiming the reply.
                        await pause()
                    return await epoch(*args, **kwargs)

                monkeypatch.setattr(svc.sessions, "current_epoch", delayed_epoch)
            else:
                key = await _queue_owner_reply(
                    plugin, svc, bubbles=["hello"] if kind == "actions" else None
                )
                claim = svc.store.claim_reply

                async def delayed_claim():
                    reply = await claim()
                    await pause()
                    return reply

                monkeypatch.setattr(svc.store, "claim_reply", delayed_claim)
            tasks.create_task(svc.deliver_once())
            if kind == "voice_blob":
                await _wait_until(
                    lambda: any(p.method == "blob.put" for p in session.pending.values())
                )
            else:
                await entered.wait()
        if kind == "voice_blob":
            session.send_lock.release()
        resume.set()
    assert not plugin.api.sent_messages and not plugin.api.sent_voices
    assert (await svc.store.one("SELECT status FROM outbox WHERE id=?", (key,)))[0] == "pending"
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert await svc.deliver_once()
        assert (await svc.store.one("SELECT status FROM outbox WHERE id=?", (key,)))[0] == "sent"
        assert len(plugin.api.sent_voices) == int(kind.startswith("voice"))
        assert len(plugin.api.sent_messages) == int(not kind.startswith("voice"))


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_unsubmitted_sticker_reuses_rate_slot_but_rechecks_library(
    telegram_owner, deleted, legacy
):
    plugin, svc = telegram_owner

    async def generate(*args, **kwargs):
        return _chat_actions_json(bubbles=[""], sticker={"label": "摸摸", "timing": "after_text"})

    async with asyncio.timeout(6), asyncio.TaskGroup() as tasks:
        async with _connection(plugin, svc):
            await _wait_until(plugin._can_poll)
            await svc.memes.upload_bytes("摸摸", _make_png_bytes())
            update = _update(11)
            update["message"]["text"] = "来张摸摸表情包"
            assert await plugin._process_poll_batch([update]) == (12, False)
            svc.ai.generate = generate
            job = await svc.store.claim()
            if legacy:
                msg = Message.model_validate(job["payload"])
                await svc.store.enqueue_reply(
                    job["id"],
                    msg,
                    "",
                    meme_tag="摸摸",
                    meme_eligible=True,
                    session_epoch=await svc.sessions.current_epoch(msg),
                )
                await svc.store.finish(job["id"])
            else:
                await svc.process(job)
            session = svc.plugin_bus.get_chat_proxy("telegram")._session
            await session.send_lock.acquire()
            tasks.create_task(svc.deliver_once())
            await _wait_until(
                lambda: any(p.method == "delivery.send_media" for p in session.pending.values())
            )
        session.send_lock.release()
    assert not plugin.api.sent_photos and not plugin.api.sent_stickers
    if deleted:
        await svc.memes.delete((await svc.store.one("SELECT id FROM meme_library"))[0])
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert await svc.deliver_once()
        assert len(plugin.api.sent_photos) + len(plugin.api.sent_stickers) == int(not deleted)
        assert (await svc.store.one("SELECT replies FROM meme_reply_frequency"))[0] == 1
        row = await svc.store.one("SELECT status FROM outbox WHERE id=?", (job["id"],))
        assert row[0] == ("cancelled" if deleted else "sent")


async def test_second_unsent_bubble_does_not_replay_first_receipt(telegram_owner, monkeypatch):
    plugin, svc = telegram_owner
    rpc = svc.plugin_bus._rpc
    attempts = 0

    async def stop_after_one(session, method, *args, **kwargs):
        nonlocal attempts
        if method == "delivery.send":
            attempts += 1
            if attempts == 2:
                raise Rejected("plugin_not_dispatched")
        return await rpc(session, method, *args, **kwargs)

    monkeypatch.setattr(svc.plugin_bus, "_rpc", stop_after_one)
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        key = await _queue_owner_reply(plugin, svc, bubbles=["first", "second"])
        await svc.deliver_once()
        row = await svc.store.one("SELECT status FROM outbox WHERE id=?", (key,))
        assert attempts == 2 and row[0] == "uncertain"
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert not await svc.deliver_once()
        assert len(plugin.api.sent_messages) == 1


@pytest.mark.parametrize(
    "code", ["plugin_not_dispatched", "onebot_not_dispatched", "plugin_dispatch_revoked"]
)
async def test_remote_failure_cannot_claim_a_delivery_never_left(telegram_owner, monkeypatch, code):
    plugin, svc = telegram_owner
    dm = svc.proactive
    rpc = svc.plugin_bus._rpc

    async def bad_receipt(session, method, *args, **kwargs):
        result = await rpc(session, method, *args, **kwargs)
        if method == "delivery.send":
            return {"ok": False, "error": code}
        return result

    monkeypatch.setattr(svc.plugin_bus, "_rpc", bad_receipt)
    async with _connection(plugin, svc):
        await _wait_until(dm.connected)
        key = await dm.enqueue("patrol", "ambiguous")
        await dm.deliver_once()
        assert await dm.delivery_status(key) == "uncertain"
        assert not await dm.deliver_once()
        assert len(plugin.api.sent_messages) == 1


async def test_owner_dm_lost_receipt_never_replays_after_reconnect(telegram_owner):
    plugin, svc = telegram_owner
    dm = svc.proactive
    send = plugin.api.send_message

    async def lost_receipt(*args, **kwargs):
        await send(*args, **kwargs)
        raise TimeoutError

    plugin.api.send_message = lost_receipt
    async with _connection(plugin, svc):
        await _wait_until(dm.connected)
        key = await dm.enqueue("patrol", "ambiguous")
        await dm.deliver_once()
        assert await dm.delivery_status(key) == "uncertain"
    assert not await dm.deliver_once()
    async with _connection(plugin, svc):
        await _wait_until(dm.connected)
        assert not await dm.deliver_once()
        assert await dm.delivery_status(key) == "uncertain"
        assert len(plugin.api.sent_messages) == 1


@pytest.mark.parametrize("stage", ["job", "outbox"])
@pytest.mark.parametrize("reason", ["expired", "disabled", "deleted", "scope_removed"])
async def test_offline_queue_still_expires_and_honors_revocation(telegram_admin, stage, reason):
    plugin, svc, admin = telegram_admin
    store = svc.store
    async with _connection(plugin, svc):
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        assert await plugin._process_poll_batch([_update(10, FRIEND_UID)]) == (11, False)
        if stage == "outbox":
            job = await store.claim()
            await store.enqueue_reply(job["id"], Message.model_validate(job["payload"]), "hello")
            await store.finish(job["id"])
    table = "jobs" if stage == "job" else "outbox"
    if reason == "expired":
        async with store.transaction():
            await store.db.execute(f"UPDATE {table} SET expires=0")
    elif reason == "deleted":
        await svc.plugin_bus.delete_plugin("telegram")
    elif reason == "scope_removed":
        await svc.plugin_bus.update_plugin("telegram", scopes=["sensors"])
    else:
        await svc.plugin_bus.update_plugin("telegram", enabled=False)
    assert await store.claim() is None
    assert await store.claim_reply() is None
    row = await store.one(f"SELECT status,payload FROM {table}")
    assert tuple(row) == ("expired" if reason == "expired" else "cancelled", None)
    assert not plugin.api.sent_messages


async def test_cancelled_switch_publishes_the_committed_state(telegram_admin):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        assert (await admin.put(_SWITCH_URL, json={"enabled": True})).status_code == 200
        await _cancel_on_commit(svc.store, admin.put(_SWITCH_URL, json={"enabled": False}))
        await _wait_until(lambda: not plugin._can_poll())
        assert not await svc.plugin_bus._load_module_switch("telegram")
        assert not svc.modules.get("telegram").enabled
        assert await plugin._process_poll_batch([_update(10)]) == (None, True)
        assert not await svc.store.one("SELECT 1 FROM jobs")


async def test_transient_switch_write_retries_only_the_frame(telegram_admin, monkeypatch):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        session = svc.modules.get("telegram")._session
        send = session.send
        attempts = []

        async def flaky_send(raw):
            frame = json.loads(raw)
            if frame.get("type") == "module.switch":
                attempts.append(frame["enabled"])
                if len(attempts) == 1:
                    raise TimeoutError
            await send(raw)

        monkeypatch.setattr(session, "send", flaky_send)
        assert (await admin.put(_SWITCH_URL, json={"enabled": False})).status_code == 200
        await _wait_until(lambda: not plugin._can_poll())
        assert attempts == [False, False]
        assert (await admin.put(_SWITCH_URL, json={"enabled": True})).status_code == 200
        await _wait_until(plugin._can_poll)
        assert attempts == [False, False, True]


async def test_repeated_switch_after_planner_read_failure_still_polls(telegram_admin, monkeypatch):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        assert (await admin.put(_SWITCH_URL, json={"enabled": False})).status_code == 200
        await _wait_until(lambda: not plugin._can_poll())

        async def fail_sync(*args):
            raise OSError("temporary journal read error")

        with monkeypatch.context() as patch:
            patch.setattr(svc.life_engine.planner, "sync_wake", fail_sync)
            response = await admin.put(_SWITCH_URL, json={"enabled": True})
            assert response.status_code == 500
        assert (await admin.put(_SWITCH_URL, json={"enabled": True})).status_code == 200
        await _wait_until(plugin._can_poll, max_wait=1)
        assert await svc.plugin_bus._load_module_switch("telegram")


async def test_switch_disposing_broken_socket_reports_saved_state(telegram_admin, monkeypatch):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        session = svc.modules.get("telegram")._session
        send = session.send

        async def broken_send(raw):
            if json.loads(raw)["type"] == "module.switch":
                raise OSError("socket broken")
            await send(raw)

        monkeypatch.setattr(session, "send", broken_send)
        result = await admin.put(_SWITCH_URL, json={"enabled": False})
        assert result.status_code == 200
        assert result.json()["enabled"] is False
        assert result.json()["status"]["online"] is False
        assert not await svc.plugin_bus._load_module_switch("telegram")
    async with _connection(plugin, svc):
        assert not plugin._can_poll()
        assert not svc.modules.get("telegram").enabled


async def test_reconnect_after_offline_reset_drops_cached_override(telegram_admin):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        assert plugin._private_allowed(FRIEND_UID)
    assert not (await admin.delete(_CONFIG_URL)).json()["pushed"]
    async with _connection(plugin, svc):
        assert plugin._config_source == "env"
        assert not plugin._private_allowed(FRIEND_UID)
        assert await plugin._process_poll_batch([_update(10, FRIEND_UID)]) == (11, False)
        assert not await svc.store.one("SELECT 1 FROM jobs")


@pytest.mark.parametrize("applied", [True, False])
async def test_pending_or_failed_reset_cannot_admit_old_allowlist(telegram_admin, applied):
    plugin, svc, admin = telegram_admin
    async with _connection(plugin, svc):
        proxy = svc.modules.get("telegram")
        await _wait_until(lambda: proxy.status_dict().get("bot_id") == BOT_ID)
        assert (await admin.delete(_CONFIG_URL)).json()["pushed"]
        previous = plugin.client.hello_payload()["initial_status"]
        assert previous["config_reset_id"] and "config_reset_id" not in proxy.status_dict()
        assert (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        started, resume = asyncio.Event(), asyncio.Event()
        update = plugin.client._rpc_handlers["config.update"]

        async def slow_reset(params):
            started.set()
            await resume.wait()
            return await update(params) if applied else {"applied": False}

        plugin.client.register_rpc("config.update", slow_reset)
        reset = asyncio.create_task(admin.delete(_CONFIG_URL))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert plugin._private_allowed(FRIEND_UID)
            # A cached env snapshot from an older reset cannot clear this guard.
            await plugin.client._send_live_frame({"type": "plugin.status", "status": previous})
            assert await plugin._process_poll_batch([_update(10, FRIEND_UID)]) == (11, False)
        finally:
            resume.set()
            response = await reset
        assert response.json()["pushed"] is applied
        assert await plugin._process_poll_batch([_update(11, FRIEND_UID)]) == (12, False)
        assert not await svc.store.one("SELECT 1 FROM jobs")


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("pause_at", ["plugin.ready", "module.switch"])
async def test_switch_during_ready_reconciles_before_poll(telegram_admin, enabled, pause_at):
    plugin, svc, admin = telegram_admin
    async with svc.store.transaction():
        await svc.store.db.execute(
            "INSERT INTO module_switches VALUES ('telegram', ?)", (not enabled,)
        )
    async with _connection(plugin, svc, pause_at=pause_at) as resume:
        response = await admin.put(_SWITCH_URL, json={"enabled": enabled})
        assert response.status_code == 200
        resume.set()
        assert await plugin.client.wait_connected(timeout=2)
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        assert plugin._module_enabled is svc.modules.get("telegram").enabled is enabled
        assert plugin.client.welcome_payload["enabled"] is enabled


async def test_switch_request_follows_replaced_proxy(telegram_admin):
    plugin, svc, admin = telegram_admin
    started, resume = asyncio.Event(), asyncio.Event()

    async def body():
        started.set()
        await resume.wait()
        yield b'{"enabled":false}'

    async with _connection(plugin, svc):
        old = svc.modules.get("telegram")
        change = asyncio.create_task(
            admin.put(_SWITCH_URL, headers={"Content-Type": "application/json"}, content=body())
        )
        await asyncio.wait_for(started.wait(), 2)
    async with _connection(plugin, svc):
        current = svc.modules.get("telegram")
        assert current is not old
        resume.set()
        assert (await asyncio.wait_for(change, 2)).status_code == 200
        assert not current.enabled
        await _wait_until(lambda: not plugin._module_enabled)
        assert await plugin._process_poll_batch([_update(15)]) == (None, True)
        assert not await svc.store.one("SELECT 1 FROM jobs")


async def _outstanding_poll(plugin, svc, user):
    """Disconnect with one getUpdates still awaiting an HTTP response."""
    plugin.enable_polling = True
    plugin._reconnect_min = 0.01
    started, reply, processed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    offsets = []
    process = plugin._process_poll_batch

    async def poll(*, offset, **_kwargs):
        offsets.append(offset)
        started.set()
        await reply.wait()
        if offset is None:
            return [_update(10, user)]
        await asyncio.Event().wait()

    async def batch(updates):
        result = await process(updates)
        processed.set()
        return result

    plugin.api.get_updates = poll
    plugin._process_poll_batch = batch
    async with _connection(plugin, svc):
        await asyncio.wait_for(started.wait(), 2)
    return reply, processed, offsets


async def test_resumed_long_poll_waits_for_identity_publication(telegram_admin, monkeypatch):
    plugin, svc, _ = telegram_admin
    reply, processed, offsets = await _outstanding_poll(plugin, svc, OWNER_UID)
    started, resume = asyncio.Event(), asyncio.Event()
    push = plugin.client.push_status

    async def delayed_status(*args, **kwargs):
        started.set()
        await resume.wait()
        await push(*args, **kwargs)

    monkeypatch.setattr(plugin.client, "push_status", delayed_status)
    async with _connection(plugin, svc):
        try:
            await asyncio.wait_for(started.wait(), 2)
            reply.set()
            await asyncio.wait_for(processed.wait(), 2)
            assert not plugin._can_poll()
            assert plugin._offset is None and plugin._rx_count == 0
        finally:
            resume.set()
        await _wait_until(lambda: offsets[-1] == 11)
        assert (await svc.store.claim())["payload"]["event_id"] == "110"


@pytest.mark.parametrize(
    ("pause_at", "abort_save"),
    [
        ("config.update", False),
        ("module.switch", False),
        ("chat.ready", False),
        ("chat.ready", True),
    ],
)
async def test_outstanding_long_poll_waits_for_new_grant_before_filtering(
    telegram_admin, pause_at, abort_save
):
    plugin, svc, admin = telegram_admin
    reply, processed, offsets = await _outstanding_poll(plugin, svc, FRIEND_UID)
    update = plugin.client._rpc_handlers["config.update"]
    applying, applied = asyncio.Event(), asyncio.Event()

    async def delayed_update(params):
        applying.set()
        await applied.wait()
        return await update(params)

    plugin.client.register_rpc("config.update", delayed_update)
    if pause_at == "config.update":
        assert not (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
    async with _connection(plugin, svc, pause_at=pause_at) as resume:
        change = None
        if pause_at == "module.switch":
            assert not (await admin.put(_CONFIG_URL, json=_ALLOW_FRIEND)).json()["pushed"]
        if pause_at == "chat.ready":
            change = asyncio.create_task(admin.put(_CONFIG_URL, json=_ALLOW_FRIEND))
            await _wait_until(lambda: cached_remote_chat_config(svc.s, "telegram") is not None)
            assert not change.done()
            if abort_save:
                change.cancel()
                await asyncio.gather(change, return_exceptions=True)
        resume.set()
        try:
            await asyncio.wait_for(applying.wait(), 2)
            reply.set()
            await asyncio.wait_for(processed.wait(), 2)
            assert not plugin.client.connected
            assert plugin._offset is None and plugin._rx_count == 0
        finally:
            applied.set()
        if change is not None and not abort_save:
            assert (await asyncio.wait_for(change, 2)).json()["pushed"]
        assert await plugin.client.wait_connected(timeout=2)
        await _wait_until(lambda: offsets[-1] == 11)
        assert offsets == [None, None, 11]
        assert await plugin.client.state_get("tg_update_offset") == {"bot_id": BOT_ID, "offset": 11}
        assert (await svc.store.claim())["payload"]["user_id"] == FRIEND_UID


async def test_old_long_poll_cannot_advance_cursor_during_new_login(telegram_admin):
    plugin, svc, _ = telegram_admin
    reply, processed, offsets = await _outstanding_poll(plugin, svc, OWNER_UID)
    started, resume = asyncio.Event(), asyncio.Event()
    new_id = str(int(BOT_ID) + 1)

    async def get_me():
        started.set()
        await resume.wait()
        return {"id": int(new_id), "is_bot": True}

    async def poll(*, offset, **kwargs):
        offsets.append(offset)
        if len(offsets) == 2:
            return [_update(401)]
        await asyncio.Event().wait()

    plugin.api.get_me = get_me
    plugin.api.get_updates = poll
    async with _connection(plugin, svc):
        try:
            await asyncio.wait_for(started.wait(), 2)
            reply.set()
            await asyncio.wait_for(processed.wait(), 2)
            assert plugin._offset is None and plugin._rx_count == 0
            assert await plugin.client.state_get("tg_update_offset") is None
            assert not await svc.store.one("SELECT 1 FROM jobs")
        finally:
            resume.set()
        await _wait_until(lambda: len(offsets) == 3)
        assert offsets == [None, None, 402]
        job = await svc.store.claim()
        assert (job["payload"]["bot_id"], job["payload"]["event_id"]) == (new_id, "501")


async def test_disable_during_reconnect_bootstrap_preserves_long_poll(telegram_admin):
    plugin, svc, admin = telegram_admin
    reply, processed, offsets = await _outstanding_poll(plugin, svc, OWNER_UID)
    get_me = plugin.api.get_me
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow_get_me():
        started.set()
        await resume.wait()
        return await get_me()

    plugin.api.get_me = slow_get_me
    async with _connection(plugin, svc):
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert (await admin.put(_SWITCH_URL, json={"enabled": False})).status_code == 200
            reply.set()
            await asyncio.wait_for(processed.wait(), 2)
            assert not plugin._can_poll()
            assert plugin._offset is None and plugin._rx_count == 0
            # The kernel also protects an inbound frame already in transit at disable.
            parsed = plugin.parse_update(_update(10))
            assert await plugin.client.emit_chat_inbound(**parsed, wait_for_ack=True) == "full"
            assert await plugin.client.state_get("tg_update_offset") is None
            assert not await svc.store.one("SELECT 1 FROM jobs")
        finally:
            resume.set()
        await _wait_until(lambda: not plugin._module_enabled)
        assert (await admin.put(_SWITCH_URL, json={"enabled": True})).status_code == 200
        await _wait_until(lambda: offsets[-1] == 11)
        assert offsets == [None, None, 11]
        assert (await svc.store.claim())["payload"]["user_id"] == OWNER_UID


@pytest.mark.parametrize("stage", ["queued", "admitting"])
async def test_disable_after_frame_queued_keeps_update_retryable(
    telegram_admin, monkeypatch, stage
):
    plugin, svc, admin = telegram_admin
    target, name = (
        (svc.plugin_bus, "_handle_chat_inbound") if stage == "queued" else (svc, "accept_from")
    )
    original = getattr(target, name)
    started, resume = asyncio.Event(), asyncio.Event()

    async def delay_admission(*args):
        started.set()
        await resume.wait()
        return await original(*args)

    monkeypatch.setattr(target, name, delay_admission)
    async with _connection(plugin, svc):
        await _wait_until(lambda: plugin.bot_id == BOT_ID)
        updates = [_update(10)]
        batch = asyncio.create_task(plugin._process_poll_batch(updates))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert (await admin.put(_SWITCH_URL, json={"enabled": False})).status_code == 200
        finally:
            resume.set()
        assert await asyncio.wait_for(batch, 2) == (None, True)
        assert not await svc.store.one("SELECT 1 FROM jobs")
        assert (await admin.put(_SWITCH_URL, json={"enabled": True})).status_code == 200
        await _wait_until(plugin._can_poll)
        assert await plugin._process_poll_batch(updates) == (11, False)
        assert (await svc.store.claim())["payload"]["user_id"] == OWNER_UID


@pytest.mark.parametrize("case", ["legacy", "missing_switch", "missing_ready", "wrong_status_id"])
async def test_sdk_legacy_welcome_or_bounded_wait_for_switch(case):
    config = _make_config(capabilities=("chat_config_sync",))
    client = HakimiPluginClient(config, handshake_timeout=0.1)
    sock = _FakeSocket()
    welcome = {"type": "plugin.welcome", "enabled": True}
    if case != "legacy":
        welcome["chat_config_sync"] = True
    await sock.push(welcome)
    task = asyncio.create_task(client._serve_session(sock))
    try:
        if case != "legacy":
            await sock.push({"type": "plugin.ready"})
            if case in {"missing_ready", "wrong_status_id"}:
                await sock.push({"type": "module.switch", "enabled": True})
            if case == "wrong_status_id":
                await sock.push({"type": "chat.ready"})
                await sock.wait_sent(lambda frame: frame.get("type") == "plugin.status")
                await sock.push({"type": "plugin.status.ack", "id": "unrelated", "ok": True})
            await sock.push({"type": "ping", "id": "during-sync"})
            await sock.wait_sent(lambda frame: frame.get("id") == "during-sync")
            assert not client.connected
            with pytest.raises(PluginRpcError, match="plugin_handshake_timeout"):
                await asyncio.wait_for(task, 1)
        else:
            assert await client.wait_connected(timeout=1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("case", ["invalid_switch", "ready_before_switch", "status_rejected"])
async def test_config_sync_rejects_invalid_activation(case):
    client = HakimiPluginClient(_make_config(capabilities=("chat_config_sync",)))
    sock = _FakeSocket()
    await sock.push({"type": "plugin.welcome", "enabled": True, "chat_config_sync": True})
    await sock.push({"type": "plugin.ready"})
    task = asyncio.create_task(client._serve_session(sock))
    try:
        if case != "ready_before_switch":
            enabled = "false" if case == "invalid_switch" else True
            await sock.push({"type": "module.switch", "enabled": enabled})
        await sock.push({"type": "chat.ready"})
        if case == "status_rejected":
            probe = await sock.wait_sent(lambda frame: frame.get("type") == "plugin.status")
            await sock.push({"type": "plugin.status.ack", "id": probe["id"], "ok": False})
        with pytest.raises(PluginRpcError, match="plugin_invalid_handshake"):
            await asyncio.wait_for(task, 1)
        assert not client.connected
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_expired_and_capacity_rejected_updates_leave_owner_chat_live(
    connected_telegram, monkeypatch
):
    plugin, bridge, svc = connected_telegram
    svc.s.session_max_files = 10
    owner = Message.model_validate(plugin.parse_update(_update(9)))
    await svc.sessions.receive(owner)
    for i in range(1, svc.s.session_max_files):
        await svc.sessions.receive(
            owner.model_copy(update={"user_id": str(i), "conversation_id": str(i)})
        )

    expired, new_group = _update(10, FRIEND_UID), _update(11, FRIEND_UID)
    for update in (expired, new_group):
        update["message"]["chat"] = {"id": int(GROUP_ID), "type": "supergroup"}
        update["message"]["text"] = "/哈基米"
    expired["message"]["date"] -= svc.s.event_ttl_seconds + 1
    statuses, offsets = [], []
    send = svc.plugin_bus._send_frame

    async def record_ack(session, frame, **kwargs):
        if frame["type"] == "chat.inbound.ack":
            statuses.append(frame["status"])
        await send(session, frame, **kwargs)

    async def poll(*, offset, **_kwargs):
        offsets.append(offset)
        if len(offsets) == 1:
            return [expired, new_group, _update(12)]
        plugin._stopped = True
        return []

    monkeypatch.setattr(svc.plugin_bus, "_send_frame", record_ack)
    plugin.api.get_updates = poll
    async with asyncio.timeout(3):
        await plugin._poll_loop()
    assert statuses == ["ignored", "limited", "accepted"]
    assert svc.counters["session_capacity"] == 1
    assert offsets == [None, 13]
    assert not bridge.closed
    assert await plugin.client.state_get("tg_update_offset") == {"bot_id": BOT_ID, "offset": 13}
    assert (await svc.store.claim())["payload"]["event_id"] == "112"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("platform", "onebot", "plugin_scope_rejected"),
        ("kind", "channel", "plugin_invalid_schema"),
    ],
)
async def test_expiry_does_not_bypass_chat_frame_checks(connected_telegram, field, value, reason):
    plugin, _, svc = connected_telegram
    frame = plugin.parse_update(_update(10))
    frame[field] = value
    frame["created_at"] -= svc.s.event_ttl_seconds + 1
    bus = svc.plugin_bus
    with pytest.raises(Rejected, match=reason):
        await bus._handle_chat_inbound(bus._sessions["telegram"], frame)


async def test_unknown_chat_rejection_does_not_confirm_updates(connected_telegram, monkeypatch):
    plugin, _, svc = connected_telegram

    async def reject(_module, _message):
        raise Rejected("unknown")

    monkeypatch.setattr(svc, "accept_from", reject)
    async with asyncio.timeout(2):
        assert await plugin._process_poll_batch([_update(10), _update(11)]) == (None, True)
    assert plugin._rx_count == 0


async def test_full_queue_only_persists_confirmed_prefix_and_retries(connected_telegram) -> None:
    plugin, _, svc = connected_telegram
    updates = [_update(10), _update(11)]
    offsets = []
    prefix = []
    plugin._reconnect_min = 0.01

    async def poll(*, offset, **_kwargs):
        offsets.append(offset)
        if len(offsets) == 1:
            return updates
        if len(offsets) == 2:
            first = await svc.store.claim()
            prefix.append(
                (
                    await plugin.client.state_get("tg_update_offset"),
                    plugin._rx_count,
                    first["payload"]["event_id"],
                )
            )
            await svc.store.finish(first["id"])
            return updates[1:]
        plugin._stopped = True
        return []

    plugin.api.get_updates = poll
    async with asyncio.timeout(3):
        await plugin._poll_loop()
    assert offsets == [None, 11, 12]
    assert prefix == [({"bot_id": BOT_ID, "offset": 11}, 1, "110")]
    assert svc.counters["admission_full"] == 1
    assert await plugin.client.state_get("tg_update_offset") == {"bot_id": BOT_ID, "offset": 12}
    assert plugin._rx_count == 2
    second = await svc.store.claim()
    assert second["payload"]["event_id"] == "111"


@pytest.mark.parametrize("disconnect", [False, True], ids=["timeout", "disconnect"])
async def test_missing_ack_preserves_update_after_commit(
    connected_telegram, monkeypatch, disconnect
) -> None:
    plugin, bridge, svc = connected_telegram
    send = svc.plugin_bus._send_frame
    statuses = []

    async def lose_first_ack(session, frame, **kwargs):
        if frame["type"] == "chat.inbound.ack":
            statuses.append(frame["status"])
            if len(statuses) == 1:
                if disconnect:
                    await bridge._server_close()
                return
        return await send(session, frame, **kwargs)

    monkeypatch.setattr(svc.plugin_bus, "_send_frame", lose_first_ack)
    # A new socket needs fresh queues. The old server may leave an unread EOF.
    replacement = _LoopbackBridge(svc.plugin_bus, "telegram") if disconnect else None
    if replacement:
        monkeypatch.setattr(plugin.client, "_connect_factory", replacement.connect_factory)
    else:
        plugin.client.config.rpc_timeout = 0.2
    update = _update(10)
    async with asyncio.timeout(2):
        assert await plugin._process_poll_batch([update]) == (None, True)
    assert statuses == ["accepted"]
    assert plugin._rx_count == 0
    assert not plugin.client._pending_chat_acks
    try:
        if replacement:
            assert await plugin.client.wait_connected(timeout=4)
        plugin.client.config.rpc_timeout = 2
        assert await plugin._process_poll_batch([update]) == (11, False)
        assert statuses == ["accepted", "duplicate"]
        assert plugin._rx_count == 1
        assert (await svc.store.one("SELECT COUNT(*) FROM jobs"))[0] == 1
    finally:
        if replacement:
            await replacement.shutdown()


async def test_reverse_rpc_during_chat_admission(connected_telegram, monkeypatch) -> None:
    plugin, _, svc = connected_telegram
    summaries = []
    original = svc.accept_from

    async def admit(module, message):
        summaries.append(await module.get_sensor_summary())
        return await original(module, message)

    monkeypatch.setattr(svc, "accept_from", admit)
    async with asyncio.timeout(2):
        assert await plugin._process_poll_batch([_update(10)]) == (11, False)
    assert "Telegram" in summaries[0]


async def test_policy_decisions_are_final_but_unknown_status_stops_batch(
    connected_telegram, monkeypatch
) -> None:
    plugin, _, svc = connected_telegram
    seen = []

    async def admit(_module, message):
        seen.append(message.event_id)
        return {"110": "ignored", "111": "limited", "112": "resting"}.get(message.event_id, "busy")

    monkeypatch.setattr(svc, "accept_from", admit)
    assert await plugin._process_poll_batch([_update(i) for i in range(10, 15)]) == (13, True)
    assert seen == ["110", "111", "112", "113"]


async def test_chat_ack_is_opt_in_and_correlated_by_type_and_id() -> None:
    client = HakimiPluginClient(_make_config())
    sock = _FakeSocket()
    client._ws = sock
    client._connected = True
    kwargs = {"platform": "telegram", "user_id": OWNER_UID}
    assert await client.emit_chat_inbound(**kwargs) is None
    first = sock.sent[0]
    task = asyncio.create_task(client.emit_chat_inbound(**kwargs, wait_for_ack=True))
    try:
        frame = await sock.wait_sent(lambda item: item["id"] != first["id"])
        state = asyncio.create_task(client.state_get("tg_update_offset"))
        req = await sock.wait_sent(lambda item: item["type"] == "state.get")
        for req_id in (first["id"], req["id"]):
            await client._dispatch_session_frame(
                sock, {"type": "chat.inbound.ack", "id": req_id, "status": "accepted"}, None
            )
        for req_id in (frame["id"], req["id"]):
            await client._dispatch_session_frame(
                sock, {"type": "kernel.result", "id": req_id, "ok": True, "result": 9}, None
            )
        assert await state == 9
        await client._dispatch_session_frame(
            sock, {"type": "chat.inbound.ack", "id": frame["id"], "status": "full"}, None
        )
        assert await task == "full"
    finally:
        await client.stop()


async def test_cancelled_chat_and_malformed_ack_do_not_leak_waiters() -> None:
    client = HakimiPluginClient(_make_config())
    sock = _FakeSocket()
    client._ws = sock
    client._connected = True
    kwargs = {"platform": "telegram", "user_id": OWNER_UID, "wait_for_ack": True}
    try:
        cancelled = asyncio.create_task(client.emit_chat_inbound(**kwargs))
        first = await sock.wait_sent(lambda frame: frame["type"] == "chat.inbound")
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not client._pending_chat_acks

        retry = asyncio.create_task(client.emit_chat_inbound(**kwargs))
        second = await sock.wait_sent(lambda frame: frame["id"] != first["id"])
        await client._dispatch_session_frame(
            sock, {"type": "chat.inbound.ack", "id": first["id"], "status": "accepted"}, None
        )
        await client._dispatch_session_frame(
            sock, {"type": "chat.inbound.ack", "id": second["id"]}, None
        )
        with pytest.raises(PluginRpcError, match="plugin_invalid_chat_ack"):
            await retry
        assert not client._pending_chat_acks
    finally:
        await client.stop()
